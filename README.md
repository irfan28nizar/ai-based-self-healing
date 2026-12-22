# AI-Based Self-Healing System

The project closes the loop of an AI-based self-healing system: three microservices are observed by Prometheus; a rule detector and an Isolation Forest detect anomalies; an analyzer ranks causes; a digital twin simulates candidate recovery strategies and ranks them; a guarded, human-approved controller applies the winner (including real container restarts through a host-side agent) and verifies it. It includes the Phase 1 microservices, Phase 2 observability stack, a Phase 3 rule-based anomaly detector, a Phase 4 root-cause analyzer, a Phase 5 guarded recovery controller, and the Phase 6-8 digital twin, incident recorder, learned detector and strategy selection. Prometheus collects service, business, and dependency-call metrics; Grafana displays service health, anomalies, and bounded diagnosis signals. The analyzer ranks evidence-backed hypotheses; the controller turns only high-confidence diagnoses into allowlisted, human-approved recovery actions.

## Services and dashboards

| Component | Address | Purpose |
| --- | --- | --- |
| User service | `http://localhost:8001` | Provides user details. |
| Order service | `http://localhost:8002` | Validates a user and creates orders. |
| Payment service | `http://localhost:8003` | Authorizes payments for orders. |
| Prometheus | `http://localhost:9090` | Scrapes and stores metrics. |
| Grafana | `http://localhost:3000` | Displays the provisioned overview dashboard. |
| Anomaly detector | `http://localhost:8004` | Evaluates Prometheus signals and reports active anomalies. |
| Root-cause analyzer | `http://localhost:8005` | Ranks likely causes for active anomalies and reports supporting evidence. |
| Recovery controller | `http://localhost:8006` | Proposes and (when approved) executes allowlisted recovery actions. |
| Incident recorder | `http://localhost:8007` | Read-only. Groups anomalies, diagnoses and actions into durable incident records (SQLite). |
| Learned detector | `http://localhost:8008` | Isolation Forest scores per service; reports anomalies, never acts. |

The API documentation is available at `/docs` on each service. Each service exposes Prometheus metrics at `/metrics`; the metrics endpoint stays available while application failures are injected. The analyzer likewise reads a 15 s recent window (`RCA_RECENT_WINDOW`) so a fresh dependency failure is named at onset instead of being diluted by earlier healthy traffic. The detector exposes `/health`, `/anomalies`, and `/metrics`. It polls Prometheus every 10 seconds, requires a signal to persist for 20 seconds before opening an anomaly (and, for the error, latency and dependency rules, to still be present in a short recent window, `RECENT_WINDOW`, default 15 s, so a brief burst does not open an anomaly and a fixed fault stops triggering quickly), and waits 30 seconds of normal behavior before resolving it. Active state is held in memory and clears if the detector restarts.

Phase 4 implementation details and acceptance criteria are documented in [PHASE4_PLAN.md](PHASE4_PLAN.md). Phase 5 details are in [PHASE5_PLAN.md](PHASE5_PLAN.md).

## Development setup

Use Python 3.12 (the version the containers run):

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## Run the demo with one command

`scripts/demo.sh` starts everything (containers, the host-side recovery agent and steady traffic) and wraps the demo steps. It creates `.admin_token` on first use (git-ignored) and uses Grafana password `test1` unless `GRAFANA_ADMIN_PASSWORD` is set. Run it from `/Users/...` with that capitalisation, or let the script correct it.

```bash
scripts/demo.sh start            # containers + recovery agent + traffic, then a health check
scripts/demo.sh fault error      # crash | error | latency | cpu | memory
scripts/demo.sh proposals        # see what the system proposed
scripts/demo.sh approve          # you approve the newest pending proposal (human in the loop)
scripts/demo.sh status           # health of every service
scripts/demo.sh stop             # stop traffic, agent and containers (volumes kept)
```

A proposal expires after two minutes, so approve soon after it appears. The step-by-step version with expected output is in [docs/DEMO.md](docs/DEMO.md).

## Start the stack

```bash
export GRAFANA_ADMIN_PASSWORD=choose-a-password   # Grafana has no default password; the user is admin
docker compose up --build
```

The detector's thresholds can be changed in the `anomaly-detector` environment in `docker-compose.yml`. Initial rules flag missing or down Prometheus targets, a 5xx share of at least 25% with at least three requests in the last two minutes, p95 latency of at least one second, or at least two order dependency failures in that window.

The root-cause analyzer exposes `/health`, `/diagnoses`, and `/metrics`. It polls the detector and Prometheus every 10 seconds. `/diagnoses` returns one entry per affected service with ranked cause hypotheses, confidence bands, observed signals, PromQL, thresholds, and missing-evidence notes. Analyzer settings live in the `root-cause-analyzer` environment in `docker-compose.yml`; the default evidence window is two minutes. Its diagnosis state is in memory and clears when the analyzer restarts.

Open Grafana and sign in with `admin` / `admin` for this local demo. The **Self-Healing Demo Overview** dashboard is provisioned automatically; its lower section shows the recovery controller (health, dry-run/live mode, kill switch, held actions, proposals, denials, action results) and the incident recorder (health, open incident, sources, incidents closed by outcome). Change the demo password before exposing Grafana outside your local machine. Prometheus retains metrics for seven days; its data and Grafana's dashboard state use Docker volumes.

Stop the services with:

```bash
docker compose down
```

Add `-v` to `docker compose down` only if you also want to remove the stored Prometheus and Grafana data.

## Generate dashboard data

Create a successful order:

```bash
curl -X POST http://localhost:8002/orders \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"user-1","item":"Wireless Mouse","amount":799}'
```

Try a missing user to record a rejected order:

```bash
curl -X POST http://localhost:8002/orders \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"missing-user","item":"Wireless Mouse","amount":799}'
```

## Demonstrate failure signals

Every service has a local development control endpoint. For example, make Payment return HTTP 503 responses:

```bash
curl -X POST http://localhost:8003/admin/failure \
  -H 'Content-Type: application/json' \
  -d '{"enabled":true,"mode":"unavailable"}'
```

Run the order request again to generate a dependency error, then view the request error rate and latency in Grafana. Prometheus continues scraping `/metrics` while the failure is active. Restore Payment with:

```bash
curl -X POST http://localhost:8003/admin/failure \
  -H 'Content-Type: application/json' \
  -d '{"enabled":false}'
```

The other failure modes are `error` (HTTP 500) and `slow` (delays normal requests). Read the current injected state with `GET /admin/failure` on the relevant service.

Phase 8 added three faults that act on the process rather than on individual requests. The service keeps answering while a CPU or memory fault is active, and Prometheus shows the effect in `process_cpu_seconds_total` and `process_resident_memory_bytes` (Grafana panels "CPU use by service" and "Memory in use by service"):

| Mode | What it does | Extra settings | Ends |
| --- | --- | --- | --- |
| `crash` | The process exits about half a second after the reply. The container stays down (`restart: "no"`), `up` goes to 0. | none | Only by restarting the container, for example `docker compose restart payment-service` |
| `cpu` | A background thread burns CPU. | `cpu_intensity` 0.1 to 1.0 (default 0.8) | Clear it, or after `max_duration_seconds` |
| `memory` | Resident memory grows in 10 MB steps up to a target, then holds. | `memory_mb` 1 to 400 (default 200) | Clear it, or after `max_duration_seconds` |

`max_duration_seconds` (default 300, at most 900) makes a forgotten CPU or memory fault end by itself. Example: `-d '{"enabled":true,"mode":"cpu","cpu_intensity":0.8,"max_duration_seconds":120}'`. The rule-based detector does not watch CPU or memory; the learned detector (`ml-detector`, see below) does.

To see a Phase 4 diagnosis, generate several order requests while Payment is failing, then inspect `http://localhost:8005/diagnoses`. The analyzer reports the active anomaly, leading dependency hypotheses, measured failure/latency evidence, the query window, and missing signals. `GET /health` returns `503` if the analyzer cannot read the detector or Prometheus. Grafana's **Root-cause hypotheses** and **Numeric evidence signals** panels show the bounded metric view; the API provides the full explanation.

An active diagnosis has this shape (observed values depend on the injected failure):

```json
{
  "analyzer_status": "healthy",
  "diagnoses_stale": false,
  "last_successful_evaluation": "2026-11-09T10:00:00Z",
  "window": "2m",
  "active_diagnoses": [
    {
      "service": "order-service",
      "status": "diagnosed",
      "related_anomaly_ids": ["order-service:dependency_failures"],
      "updated_at": "2026-11-09T10:00:00Z",
      "hypotheses": [
        {
          "rank": 1,
          "cause": "payment-service is failing or degraded",
          "confidence": "medium",
          "explanation": "Order-service telemetry shows elevated failures on calls to payment-service.",
          "evidence": [
            {
              "signal": "dependency failure ratio",
              "observed": 0.75,
              "threshold": ">=50%",
              "window": "2m",
              "promql": "...",
              "dependency": "payment-service",
              "unit": "ratio"
            }
          ]
        }
      ],
      "missing_evidence": []
    }
  ],
  "recent_changes": []
}
```

## Digital twin (Phase 6)

`simulator/` runs the real detector, analyzer and recovery controller against a deterministic model of the three services on a virtual clock. It cannot reach live services, and everything it prints is labelled **simulated**.

```bash
.venv/bin/python -m simulator list                       # 21 scenarios
.venv/bin/python -m simulator run                        # reports in simulator/out/ (git-ignored)
.venv/bin/python -m simulator run payment_target_down    # one scenario
.venv/bin/python -m simulator compare                    # diff against simulator/baselines/v1
.venv/bin/python -m simulator compare --set detector.alert_for_seconds=10   # what-if threshold sweep
.venv/bin/python -m simulator baseline                   # rewrite the baseline (review the diff first)
```

Each scenario in `simulator/scenarios/*.toml` has an `[expect]` block; a scenario marked `known_failure` documents an open defect and fails the test suite if it starts passing, so the marker is removed deliberately. The twin does not execute PromQL, so the live Compose demo is still the check for query correctness. See [PHASE6_PLAN.md](PHASE6_PLAN.md).

## Incident recorder (Phase 7)

`incident-recorder` (`http://localhost:8007`) polls the detector, analyzer and controller every 10 s and keeps one record per incident in SQLite on the `recorder-data` volume. It only reads; it cannot approve or execute anything, and the other components work the same if it is down.

- An incident opens when an anomaly becomes active. It closes after 60 s with no active anomaly and no pending, approved or executing proposal. It has an `outcome`: `self_resolved`, `resolved_after_action`, `action_failed` (an executed action that did not verify), `unresolved_at_close` (open longer than six hours) or `monitoring_lost` (a source was unreadable for five minutes).
- A record (`incident.v1`) holds anomalies, a diagnosis snapshot whenever the leading hypothesis changes, controller actions with the claimed approver and verification evidence, policy decisions and monitoring gaps. Free-text explanations are not stored.
- If a source is unreachable or reports itself unhealthy, the recorder never opens or closes an incident on that data: `/health` returns `503` and the gap is written on the open incident.
- Every anomaly, diagnosis and proposal carries `rules_version` and `config_hash` (also in each component's `/health`), and each diagnosis hypothesis has a stable `cause_code` (for example `dependency_degraded:payment-service`) beside the display text. A record lists the versions that were in force during the incident. Bump `RULES_VERSION` in a component whenever its decision logic changes.
- Retention: 500 incidents or 30 days, whichever limit is reached first; open incidents are kept.

```bash
curl http://localhost:8007/incidents?state=open
curl http://localhost:8007/incidents/inc-1
```

**Review.** A person can confirm or correct what the system concluded about a *closed* incident:

```bash
python -m incident_review list                       # closed incidents with no review yet
python -m incident_review show inc-1                 # timeline: anomalies, diagnoses, decisions, proposals
python -m incident_review review inc-1 \
  --cause dependency_degraded:payment-service \
  --helpful yes --action not_applicable --reviewer "Your Name" --note "optional, 500 chars max"
```

`--cause` is a `cause_code` or `unknown`; `--helpful` is `yes|partly|no`; `--action` is `yes|no|not_applicable`. The same review is `POST /incidents/{id}/review` with those fields as JSON. A later review does not overwrite the earlier one: every version is kept and the latest counts. The reviewer is a claim until Phase 8 adds authentication. Notes that look like an email address or contain six or more digits in a row are rejected. Labels live only in the incident store and never become Prometheus labels. `GET /incidents/export?reviewed=true` returns reviewed incidents in the format the evaluation harness (slice 7.4) reads; it leaves out the free-text note.

## Evaluation (Phase 7)

`python -m evaluation` scores how good the diagnoses are. Each twin scenario has a `[[truth]]` block (what is actually wrong and when, derived from its faults), and the real incident recorder runs inside the twin, so every scenario yields incident records that are scored against that truth. It needs no network.

```bash
python -m evaluation run                      # synthetic set -> evaluation/out/synthetic.{json,md}
python -m evaluation compare                  # exit 1 on any change from evaluation/baselines/v1/synthetic.json
python -m evaluation compare --override detector.alert_for_seconds=10   # what-if
python -m evaluation baseline                 # rewrite the baseline, deliberately, after reviewing the diff
curl 'localhost:8007/incidents/export?reviewed=true' > export.json
python -m evaluation run --set reviewed --input export.json
```

Metrics: top-1 and top-2 accuracy (a justified abstention counts for top-1; `top1_strict` does not), time to correct, **time wrong** (seconds a diagnosis blamed a different service than the true one, including a 120 s tail after a fault clears), missed detections, false incidents, a confidence-band table of counts (never stated as probabilities), abstention quality, **unsafe proposals** (must stay 0) and a per-service breakdown. The synthetic set is deterministic, so `compare` requires an exact match and says whether a metric got worse. Reviewed live incidents are reported separately, with their case count, and are never pooled with the synthetic set. Scoring definitions are in `evaluation/scoring.py`. Times have 10 s resolution (the recorder's poll interval).

## Strategy selection and calibration (Phase 8)

For a diagnosed fault the controller simulates every candidate recovery strategy (`wait`, `clear`, `restart`, `shed_load`, `throttle`, `fail_fast`), scores them with a fixed rule (`1.0 x recovery seconds + 0.5 x failed requests + 30 x risk`, lower is better; a strategy that does not restore health ranks last) and proposes the winner through the same gates as before. It is on in Compose (`RC_STRATEGY_SELECTION`, off in code), still defaults to dry-run, and still needs approval with the admin token.

```bash
curl localhost:8006/strategies            # latest ranked table per diagnosed service, plus the strategy catalogue
curl localhost:8006/strategies/cpu        # what the twin would rank for a fault class right now (read-only)
curl localhost:8006/proposals             # each proposal carries its `strategy` ranking and, once executed, its `prediction`
```

The services accept bounded, self-expiring stabilisers at `POST /admin/mitigation` (`shed_load` with `shed_fraction`, `throttle`, and for order-service `fail_fast`; `{"kind": "none"}` clears). The ranking uses action models fitted from live runs (`strategy/calibration.json`); `python -m calibration.live_runs` re-measures them, `python -m calibration.report` refits and writes `calibration/report.md` (including a held-out check), and `python -m calibration.e2e_live` runs the whole loop live. Every executed proposal records the twin's predicted recovery time beside the measured one (`rc_prediction_*` metrics, Grafana panel "Predicted vs measured recovery time").

## Documentation

- [docs/SYSTEM_AND_TECH_STACK.md](docs/SYSTEM_AND_TECH_STACK.md): how the system works and the technology used.
- [docs/VIVA_STUDY_GUIDE.md](docs/VIVA_STUDY_GUIDE.md): modules, concepts and likely viva questions.
- [docs/DEMO.md](docs/DEMO.md): scripted live demo for every fault.
- [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md): measured results (generated from checked-in measurement files).
- [docs/FUTURE_WORK.md](docs/FUTURE_WORK.md): what is deliberately not built.
- [PHASE8_PLAN.md](PHASE8_PLAN.md), [MASTER_ROADMAP.md](MASTER_ROADMAP.md), [evaluation/PROMOTIONS.md](evaluation/PROMOTIONS.md): plan, history and rule-change records.

## Learned detector: Isolation Forest (Phase 8)

`ml-detector` (`http://localhost:8008`) runs beside the rule detector. It scores each service every 10 s with two Isolation Forests (all features, and a resource forest on request rate, CPU and memory) trained only on healthy behaviour (`ml/models/iforest.3/`), opens an anomaly after the score stays over the service's threshold for 20 s and resolves after 30 s of normal scores. Anomalies have the rule detector's shape plus `source`, `score`, `threshold` and `top_features`. It only reports; it contains no code that approves or acts.

```bash
curl localhost:8008/anomalies        # active anomalies, same shape as :8004
curl localhost:8008/scores           # latest score, threshold and top contributing features per service
```

Retrain from healthy data (needs the stack up, takes an hour of traffic):

```bash
.venv/bin/pip install -r requirements-dev.txt                    # includes scikit-learn
.venv/bin/python -m ml.healthy_traffic --minutes 60              # note the printed start time
.venv/bin/python -m ml.collect --start <start> --end <end> --out ml/data/healthy.csv
.venv/bin/python -m ml.train --data ml/data/healthy.csv --traffic-start <start> --out ml/models/iforest.3
.venv/bin/python -m ml.compare_live --reps 2                     # rules vs learned on every fault, writes ml/reports/
```

Model files are pickles: load only the ones from this repository (the loader refuses a different scikit-learn version or feature list). Results and limits are in [docs/FINAL_REPORT.md](docs/FINAL_REPORT.md).

## Metrics included

- Request totals by service, method, route template, and status code.
- Request latency histograms and in-progress request counts.
- Order creation outcomes and successful payment authorizations.
- Prometheus scrape health for each service.

Metric labels use route templates rather than user-supplied IDs to keep metric series bounded.

Order-service dependency telemetry uses `dependency_requests_total{caller,dependency,operation,outcome}` and `dependency_request_duration_seconds`. Labels are fixed service and operation names with outcomes `success`, `http_error`, `timeout`, or `connection_error`. An expected user lookup `404` is treated as a normal dependency response. No user, order, or transaction identifiers are added to metrics. Grafana shows bounded cause/confidence and numeric evidence signals; use `http://localhost:8005/diagnoses` for explanations and PromQL details.

Diagnosis is based on aggregate metrics and temporal correlation. It cannot prove that a dependency caused a particular request failure, and no-traffic or missing telemetry yields insufficient evidence. The analyzer does not trigger restarts or other recovery actions.

## Phase 5 — Recovery controller

The recovery controller (`http://localhost:8006`) watches the analyzer's `/diagnoses` output every 15 seconds and creates a **proposal** when a high-confidence diagnosis maps to an allowlisted action. It starts in **dry-run mode** (`RC_DRY_RUN=true`) — proposals appear in the API but no action is ever taken until dry-run is explicitly disabled.

### Safety gates

| Gate | Behaviour |
| --- | --- |
| Dry-run mode | `RC_DRY_RUN=true` (default). Proposals are created with status `dry_run`; nothing is executed. Set `false` to enable execution. |
| Kill switch | `RC_KILL_SWITCH=true` sets the initial state. `POST /kill-switch {"enabled": true}` engages (or releases) it at runtime with no restart; it blocks new proposals, approvals and execution, and every change is audited. It needs the admin token (see below).|
| Confidence allowlist | Only `high` confidence diagnoses trigger proposals by default (`RC_ALLOWED_CONFIDENCE=high`). |
| Human approval | Every proposal requires an explicit `POST /proposals/{id}/approve` call before execution. |
| Proposal expiry | Approvals are bound to the proposal ID and expire after `RC_APPROVAL_EXPIRY_SECONDS` (default 120 s). |
| Cooldown | `RC_COOLDOWN_SECONDS` (default 300 s) must elapse between repeated actions for the same service. |
| Deduplication | A new proposal is not created while another is pending, approved, or executing for the same action. |
| Hold after a failed verification | If verification reports `failed`, further proposals for that action are denied (`action_held_after_failed_verification`) until a human releases the hold with `POST /holds/{action_id}/release` (optional `{"releaser": "name"}`) or the incident ends. `GET /holds` lists them. Released holds and incident ends are audited; the per-incident cap below still applies after a release. |
| Proposal cap per incident | At most `RC_MAX_PROPOSALS_PER_INCIDENT` (default 3) proposals per action per incident, so an unattended incident stops re-proposing after every expiry (`incident_proposal_limit_reached`). An incident, for the controller, is a period in which a diagnosis keeps implying the action; it ends after `RC_INCIDENT_QUIET_SECONDS` (default 120 s) without one, which also resets the count. |

### Allowlisted actions

The only actions the controller can execute are calls to the existing development failure-control endpoints:

| Action ID | Target | What it does |
| --- | --- | --- |
| `clear_payment_failure` | payment-service | `POST /admin/failure {"enabled": false}` |
| `clear_user_failure` | user-service | `POST /admin/failure {"enabled": false}` |
| `clear_order_failure` | order-service | `POST /admin/failure {"enabled": false}` |

No Docker socket access, no shell commands, no credentials in config.

### Proposal → approve → verify workflow

An injected failure (`/admin/failure`) keeps the service's `/metrics` reachable, so Prometheus still reports it `up`. The analyzer therefore diagnoses it with **medium** confidence ("payment-service is failing or degraded"), and the controller's default allowlist is **high** only, so by default **no proposal is created** for an injected failure. This is deliberate: the controller only acts on strong evidence. Two ways to see a proposal:

```bash
# Option A (high confidence): stop the container so Prometheus sees it down.
docker compose stop payment-service
# ...send a few orders, wait ~60-90 s, then:
curl http://localhost:8006/proposals        # dry_run proposal for clear_payment_failure

# Option B (injected failure): also allow medium confidence for the demo.
#   In docker-compose.yml set RC_ALLOWED_CONFIDENCE: "high,medium", then:
docker compose up -d recovery-controller
curl -X POST http://localhost:8003/admin/failure \
  -H 'Content-Type: application/json' \
  -d '{"enabled":true,"mode":"unavailable"}'
# ...send a few orders, wait ~60-90 s, then:
curl http://localhost:8006/proposals
```

Note that without the recovery agent (`RC_AGENT_URL` unset) in Option A the allowlisted action calls `/admin/failure` on a stopped container, so it fails by design; with the agent, as `docker-compose.yml` configures it, Option A proposes `restart_payment_service` instead (next section) (the twin's `payment_target_down` scenario shows this); Option B is the path where approval can actually succeed. To execute, set `RC_DRY_RUN: "false"`, restart the controller, then approve:

```bash
curl -X POST http://localhost:8006/proposals/{proposal_id}/approve \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'content-type: application/json' -d '{"approver": "your name"}'   # body optional; the name is a claim, the token is the authentication
curl http://localhost:8006/audit            # proposal, approval, execution and verification
```

### Real container restarts and the admin token (Phase 8)

A crashed service (`up` is 0) cannot be fixed by clearing an injected failure, so the controller can propose a **restart** instead (`restart_user_service`, `restart_order_service`, `restart_payment_service`). The controller never touches Docker. It asks the **recovery agent**, a small program that runs on your computer (not in a container), which can restart exactly those three services and nothing else.

Three things guard it:

- **Admin token.** Approving a proposal, the kill switch, releasing a hold and the agent all need `Authorization: Bearer <token>`. The token is the `ADMIN_TOKEN` environment variable (at least 16 characters); it is never committed. If it is missing, those endpoints refuse every request instead of falling open. Reading state needs no token.
- **Dry-run and approval.** Restarts are proposed in dry-run too, but only run when `RC_DRY_RUN=false` and you approve. Dry-run never calls the agent.
- **The agent's own limits.** At most one restart per service every 30 s (`AGENT_MIN_INTERVAL_SECONDS`), a kill switch (`POST /kill-switch` on the agent, or create the file `.recovery_agent_kill`), and an audit line per request in `recovery_agent_audit.log` (both runtime files are git-ignored). The agent listens on `127.0.0.1:8009`; the controller reaches it through `host.docker.internal`.

```bash
export ADMIN_TOKEN=$(openssl rand -hex 24)          # keep it private
.venv/bin/python -m recovery_agent                  # terminal 1: leave running
RC_DRY_RUN=false docker compose up -d --build       # terminal 2 (the same ADMIN_TOKEN must be exported)
# send traffic, then crash a service:
curl -X POST http://localhost:8003/admin/failure -H 'content-type: application/json' -d '{"enabled":true,"mode":"crash"}'
# ~40 s later the controller proposes restart_payment_service:
curl http://localhost:8006/proposals
curl -X POST http://localhost:8006/proposals/{proposal_id}/approve -H "Authorization: Bearer $ADMIN_TOKEN"
```

The restart is verified through `up` (back to 1), so it does not depend on traffic. Restart actions are only offered when `RC_AGENT_URL` is set (docker-compose.yml sets it); without it the controller behaves as before. In the digital twin, set `restart_enabled = true` in a scenario's `[controller]` table (see `crash_restart`).

Dry-run creates one proposal per incident (it closes when the diagnosis clears); an unapproved proposal expires after `RC_APPROVAL_EXPIRY_SECONDS` and a fresh one can then be created.

After the action is called, the controller polls Prometheus for up to `RC_VERIFY_WINDOW_SECONDS` (default 60 s). Recovery requires both that the target's `up` is 1 and that its own 5xx ratio over the last 30 s is 0; no traffic or a missing series is never treated as recovery. It reports `succeeded` (condition held), `failed` (observed not to hold, including a target that is down) or `unknown` (could not be observed); it never claims success on the HTTP call result alone.

### Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | `200` if healthy, `503` if analyzer unreachable |
| `GET` | `/proposals` | All proposals with their current status |
| `GET` | `/proposals/{id}` | Single proposal detail |
| `POST` | `/proposals/{id}/approve` | (admin token) Approve a pending proposal (must be within expiry window). Optional body `{"approver": "name"}` (letters, digits, space, `.`, `_`, `-`, up to 40; stored as a claim until Phase 8 authentication, `unspecified` if omitted) |
| `GET` | `/decisions` | Policy decisions (proposed or denied with reason), recorded when a service's decision changes |
| `GET` | `/kill-switch` | Current kill-switch state |
| `POST` | `/kill-switch` | Engage or release the kill switch at runtime (admin token) |
| `GET` | `/holds` | Actions held after a failed verification, the per-incident proposal counts and the limits |
| `POST` | `/holds/{action_id}/release` | Release a hold (admin token; audited) |
| `GET` | `/audit` | Full audit log (last 200 records) |
| `GET` | `/metrics` | Prometheus metrics |
