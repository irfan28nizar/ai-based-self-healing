# AI-Based Self-Healing System: Technology Stack and How the System Works

Written for: the project's examiners and any engineer reading the system for the first time. For viva preparation see [VIVA_STUDY_GUIDE.md](VIVA_STUDY_GUIDE.md); for the scripted demo see [DEMO.md](DEMO.md).

## 1. What the system does

The system watches a small microservice application, notices when something goes wrong, works out what is wrong, tries each possible recovery in a simulation (a digital twin), picks the best one, and, after a human approves, applies it to the real system and checks that it worked.

```
Observe → Model → Detect → Diagnose → Simulate strategies → Decide → Recover → Verify
```

| Step | What happens | Component |
| --- | --- | --- |
| Observe | Every service exports numbers (request counts, latency, errors, CPU, memory, calls to dependencies). Prometheus collects them every few seconds. | Prometheus, `/metrics` on each service |
| Model | A model of "normal" is learned from an hour of healthy traffic. | Isolation Forest (`ml/`) |
| Detect | Two detectors run side by side: hand-written rules and the learned model. | `anomaly-detector` (rules), `ml-detector` (learned) |
| Diagnose | Evidence is gathered and ranked into likely causes, with a confidence band. | `root-cause-analyzer` |
| Simulate | For the diagnosed fault, every candidate strategy is simulated on a virtual clock using action models calibrated from real runs. | `strategy/` |
| Decide | The strategies are scored and ranked; the winner becomes a recovery *proposal*. Safety gates decide whether it may go ahead. | `recovery-controller` |
| Recover | After human approval, the action runs: an HTTP call to the service's own bounded endpoint, or a container restart through a host-side agent. | controller, `recovery_agent/` |
| Verify | Prometheus is queried to confirm the fault is really gone. Success is never assumed from the call alone. | controller |

Everything is recorded: the incident recorder keeps one durable record per incident (what was detected, diagnosed, proposed, done, and verified), and Grafana shows the loop live.

## 2. The application being protected

Three small FastAPI services in a chain:

- **user-service** (8001): returns user details.
- **order-service** (8002): validates a user, then asks the payment service to authorise a payment, then confirms the order.
- **payment-service** (8003): authorises payments.

If payment fails, orders fail, which is exactly the cascading behaviour a real system shows. Each service has an `/admin/failure` endpoint used to inject faults for the demo (a real system would not have this; here it is the "fault generator") and `/admin/mitigation` for the bounded stabilisers.

### Faults the system handles (owner's priority order)

| Priority | Fault | How it is injected | What the user sees |
| --- | --- | --- | --- |
| 1 | Crash | process exits; the container stays down | every request fails |
| 2 | Error burst | the service returns HTTP 500 | requests fail |
| 3 | Latency | each request is delayed | requests are slow |
| 4 | Dependency failure | payment returns 503 and order-service reports 502 | orders fail |
| 5 | CPU saturation | a thread burns CPU | service keeps answering |
| 6 | Memory pressure | resident memory grows | service keeps answering |

## 3. Technology stack

| Layer | Technology | Why it is used |
| --- | --- | --- |
| Language | Python 3.12 | one language for services, detectors, twin and tooling |
| Web framework | FastAPI 0.116 + Uvicorn | small, typed HTTP APIs with automatic `/docs`; async I/O for the pollers |
| HTTP client | httpx | async client used by pollers, controller and order-service |
| Data validation | Pydantic (via FastAPI) | request bodies such as fault configuration are validated and bounded |
| Metrics | `prometheus-client`; Prometheus 2.54 | pull-based time-series storage; PromQL for rates, ratios and quantiles |
| Dashboards | Grafana 11.2 (provisioned from files) | the only UI; no custom front end |
| Machine learning | scikit-learn `IsolationForest`, NumPy, joblib | unsupervised anomaly detection trained on healthy data only |
| Containers | Docker, Docker Compose | the whole system starts with one command |
| Storage | SQLite (incident recorder) | durable incident records without a database server |
| Testing | pytest, pytest-asyncio, FastAPI TestClient | about 400 automated tests |
| CI | GitHub Actions | runs the test suite on every pull request |
| Digital twin | pure Python, virtual clock | deterministic simulation of services and strategies |

Deliberately **not** used (documented as future work): PostgreSQL, an API gateway, a React front end, Kubernetes, multi-user login. Grafana is enough as the dashboard and one admin token is enough for one admin.

## 4. Components in detail

### 4.1 Services and observability (`services/user`, `order`, `payment`, `shared`)

Each service records `http_requests_total`, `http_request_duration_seconds`, business events, and (for order-service) `dependency_requests_total` and `dependency_request_duration_seconds`, which show how its calls to user and payment went. `process_cpu_seconds_total` and `process_resident_memory_bytes` come from the Prometheus client. `shared/failure_control.py` holds the fault modes (`unavailable`, `error`, `slow`, `crash`, `cpu`, `memory`) and the mitigations (`shed_load`, `throttle`, `fail_fast`). Metrics endpoints stay reachable during injected faults so the monitoring never goes blind.

### 4.2 Rule detector (`services/anomaly_detector`, port 8004, `detector-rules.1`)

Polls Prometheus every 10 s and applies fixed rules: a target that is down, a 5xx share of at least 25 % (with enough requests), p95 latency of at least 1 s, or repeated dependency failures from order-service. A condition must persist for 20 s before an anomaly opens and 30 s of normal behaviour must pass before it resolves (debouncing), and a short "recent window" stops a fixed fault from lingering. Rules are explainable but cannot see anything they were not written for (CPU, memory, mild latency).

### 4.3 Learned detector (`ml/`, `services/ml_detector`, port 8008, `iforest.3`)

An **Isolation Forest** is an unsupervised model: it builds many random trees that try to isolate each data point, and points that are easy to isolate (few splits) are unusual. It is trained **only on healthy behaviour**, so it needs no examples of faults.

- Features per service per 30 s window: request rate, error ratio, p95 latency, CPU cores used, memory, and for order-service the dependency failure rate.
- Training data: about an hour of healthy traffic with a varying request rate (idle, low, medium, high), collected from the live stack (`python -m ml.collect`), stored as `ml/data/healthy.csv` with its checksum.
- One model per service. The threshold is the lowest percentile of the healthy calibration scores that gives no debounced false alert; a held-out healthy block reports the false-positive rate.
- **Two forests per service (`iforest.3`).** One uses all six features; a second, the *resource forest*, uses only request rate, CPU and memory, because in the all-feature forest a CPU spike was diluted by the five unchanged features (score 0.687 against threshold 0.692, so the CPU fault was missed). The service is anomalous if either forest breaches. Live: a CPU fault scored 0.74 against 0.64 (detected). Memory could not be seen by any forest (a value beyond the healthy range scores no higher than its edge), so the detector also has a simple *envelope check*: memory above 1.5x the highest healthy value raises an anomaly (group `envelope`). Live, 299 MB against a ~50 MB baseline was detected and recovered by an approved restart. Cost: the resource forests are noisier (they also flag an idle stack and a service whose memory has not warmed up to the training baseline).
- **Training data and results (`iforest.3`).** Trained on 3 hours of healthy traffic (35,016 orders, none failed) from a freshly restarted stack, split by 10-minute cycle into 12 training, 3 calibration and 3 held-out cycles. The alert threshold is the most sensitive quantile with no debounced alert on calibration data, but never below 1.05 times the highest calibration score. Held-out healthy false alerts: 0 for five of six forests, 1 for payment's resource forest. Live (3 repetitions per fault): crash 3/3, severe latency 3/3, mild latency 3/3, memory 3/3, CPU 2/3, error 1/3, dependency 0/3 (the rules catch error and dependency 3/3 each); 0 false positives in a 10-minute healthy soak for both detectors.
- The model files are stamped (`iforest.3`) so every anomaly says which model raised it. It exposes the same anomaly shape as the rules plus `score`, `threshold` and `top_features` (which features moved furthest).
- It can only report; it contains no code that approves or acts (a test scans its source).

### 4.4 Root-cause analyzer (`services/root_cause_analyzer`, port 8005, `rca-rules.3`)

For every service with an active anomaly it queries Prometheus for evidence (is the target up, how are order-service's calls to each dependency doing) and produces ranked hypotheses with a stable `cause_code` (for example `dependency_unavailable:payment-service`) and a confidence band (high, medium, low). Order-service's own symptom is attributed to the dependency that is actually failing. When the learned detector flags a service that the rules say nothing about, and its strongest feature is CPU or memory, the analyzer adds a medium-confidence `cpu_saturation` or `memory_pressure` diagnosis.

### 4.5 Strategy selection and the digital twin (`strategy/`, `simulator/`, `evaluation/`)

Two related ideas:

1. **The Phase 6 twin (`simulator/`)** runs the *real* detector, analyzer and controller code against a deterministic model of the three services on a virtual clock. It has 25 scenarios and a baseline, so any change to decision logic shows up as a diff. It cannot reach live services.
2. **The strategy simulator (`strategy/`)** takes one diagnosed fault and, for each candidate strategy (`wait`, `clear`, `restart`, `shed_load`, `throttle`, `fail_fast`), simulates a bounded horizon second by second. Each strategy has an *action model* (does it restore health, how long until it takes effect, how much downtime it causes, what residual harm remains) fitted from live measurements (`calibration/`). The result is ranked by a fixed score:

```
score = 1.0 × recovery seconds + 0.5 × failed requests + 30 × risk      (lower is better)
```

A strategy that does not restore health inside the horizon is charged 500 s instead of a recovery time, so it ranks last. "Do nothing" is always a candidate, so the system can decide to wait. The same inputs always give the same ranking.

The **evaluation harness (`evaluation/`)** scores diagnoses against the known truth of each twin scenario (top-1/top-2 accuracy, time wrong, false incidents, unsafe proposals, which must be zero).

### 4.6 Recovery controller (`services/recovery_controller`, port 8006, `controller-rules.4`)

Turns a diagnosis into a proposal and, if allowed, into an action. Every proposal passes ordered gates:

1. kill switch off; 2. its inputs are healthy; 3. diagnosis is a real diagnosis; 4. confidence is in the allowed set (default: high only); 5. the cause maps to an allowlisted action (with strategy selection on, the twin's winner decides, and if waiting wins no proposal is made); 6. no identical active proposal; 7. cooldown elapsed; 8. no hold after a failed verification; 9. incident proposal cap not reached.

Defaults are safe: **dry-run on** (proposals are made but never executed), actions need **human approval** with an admin token, the **kill switch** stops everything, and a failed verification **holds** the action until released. The action registry is a fixed list; each entry names a target, an endpoint or the restart route, a payload and a verification query. After an action the controller polls Prometheus until the postcondition holds, and records the twin's prediction next to what actually happened.

### 4.7 Recovery agent (`recovery_agent/`, host port 8009)

The only thing that can restart a container. It runs on the host (not in a container), accepts `POST /restart/{service}` for exactly `user-service`, `order-service`, `payment-service`, requires the admin token, allows one restart per service per 30 s, honours its own kill switch, and writes an audit line for every request. It runs one fixed command, `docker compose restart -t 10 <service>`, with no shell. The Docker socket is never mounted into any container.

### 4.8 Incident recorder (`services/incident_recorder`, port 8007)

Read-only. Groups anomalies, diagnoses, proposals, policy decisions and verification into one durable SQLite record per incident, stamped with the rule versions in force. It also stores the strategy ranking and the prediction-versus-measurement of each action. A person can review a closed incident (`python -m incident_review`); reviews feed the evaluation as a separate "reviewed" set.

### 4.9 Grafana and Prometheus (`monitoring/`)

Prometheus scrapes all services and the detectors. Grafana is provisioned from files: service health, request and error rates, latency, CPU and memory, anomaly state, diagnosis evidence, controller proposals and actions, learned-detector score versus threshold, strategy scores and predicted-versus-measured recovery time.

## 5. A worked incident, end to end

1. Payment-service crashes. Its container stays down, `up{job="payment-service"}` becomes 0 at the next scrape.
2. About 25 s later the rule detector opens an anomaly (target unavailable); the learned detector flags a score above its threshold shortly after.
3. The analyzer sees order-service's calls to payment failing while payment's target is down and diagnoses `dependency_unavailable:payment-service` with high confidence.
4. The controller classifies the fault as a crash. The twin ranks `restart` first (it is the only strategy that restores health) and `wait` last. The ranked table is attached to the proposal.
5. In dry-run mode the proposal is only displayed. In live mode it waits for approval; the admin approves with the token.
6. The controller asks the recovery agent to restart payment-service. The agent checks token, allowlist and rate limit, runs the single allowed command and writes an audit line.
7. The controller polls Prometheus until `up` is 1 again (and, for other actions, until the 5xx ratio is 0) and marks the proposal `succeeded`. It stores the twin's predicted recovery time beside the measured one.
8. The incident recorder closes the incident after a quiet period and stores the complete record.

## 6. Safety design (why this is safe to demonstrate)

- Dry-run is the default; execution needs `RC_DRY_RUN=false` **and** an approval **and** a valid admin token.
- The controller can call only the fixed registry actions; the agent can restart only three named containers with one command; neither can run arbitrary commands.
- Rate limits, cooldowns, incident caps, holds after failed verification and two kill switches (controller and agent).
- Mitigations expire by themselves; CPU and memory faults end by themselves after a bounded time.
- The simulator, strategy and evaluation packages contain no network code (tests check the source).
- The learned detector can only report.
- The admin token never appears in logs or the audit file (tested and checked live).
- Changes to decision logic bump a version (`detector-rules`, `rca-rules`, `controller-rules`, `iforest`), are checked against twin and evaluation baselines, and are written up in `evaluation/PROMOTIONS.md`.

## 7. Evaluation metrics

Reported from the design document: detection rate and false-positive rate per detector, mean time to detect (MTTD), mean time to recover (MTTR), recovery success rate, downtime and failed requests, simulation-to-reality consistency, and recovery safety (unsafe actions: zero). The measured numbers and their run counts are in [FINAL_REPORT.md](FINAL_REPORT.md); synthetic (twin) results and live results are never mixed.

## 8. Known limits

- "Normal" is the demo traffic. A very different but harmless traffic pattern may look unusual to the Isolation Forest.
- An Isolation Forest trained only on healthy data saturates for points outside the healthy range, so a single moving feature (for example the error ratio) can be diluted; the rules cover such faults, which is why both detectors run.
- The twin is calibrated and tested on the same stack; nothing is claimed beyond it.
- CPU and memory faults do not hurt users on this stack; the twin keeps a documented exposure floor for them (a design judgement, not a measurement).
- One incident at a time, three services, one admin, no production hardening (see [FUTURE_WORK.md](FUTURE_WORK.md)).
