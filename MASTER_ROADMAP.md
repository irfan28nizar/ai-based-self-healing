# AI-Based Self-Healing System — Master Roadmap and Handoff

**Purpose:** This is the single starting document for anyone continuing the project. It records the current implementation, architecture, repository layout, technology choices, eight-phase roadmap, boundaries, and a copy-ready continuation prompt.

**Status at handoff (updated 2026-12-17):** Phases 1–8 are implemented in the local demo (Phase 6's optional live calibration, slice 6.6, was superseded by Phase 8 slice 8.6). The latest recorded test run was `python -m pytest -q` with **431 passed** on Python 3.12 with the pinned versions, and CI runs the same suite on every push and pull request. Phase 8 (section 5A of this file, decisions D19–D28 confirmed by the owner on 2026-12-17) closed the loop: crash, CPU and memory faults, a host-side recovery agent with an admin token (`controller-rules.3`), an Isolation Forest detector beside the rules (`iforest.3`, two forests per service) with a live comparison, bounded mitigations and twin-driven strategy selection (`rca-rules.3`, `controller-rules.4`), calibration of the twin from live runs with a held-out check, Grafana panels, a scripted demo and a final report (`docs/`). The rules bumps in slices 8.4 and 8.5 and the calibration change in 8.6 were merged by the assistant under the owner's 2026-12-17 instruction to complete the project without further questions; their `evaluation/PROMOTIONS.md` entries are not yet signed by the owner. Twelve defects found by the twin or the Phase 5 review have been fixed; the live-PromQL risk was closed in slice 7.0.

## 1. Project objective

Build a small, inspectable self-healing system for a three-service order flow. It should detect sustained service problems, explain likely causes using evidence, and recommend and execute narrowly bounded recovery actions under explicit safeguards. The project is a learning/demo system, not production-ready infrastructure.

The system must prefer safe, explainable behavior:

- Detect before diagnosing; diagnose before changing anything.
- Keep metrics and labels bounded. Never put user, order, transaction IDs, request bodies, URLs with IDs, or exception text into metric labels.
- Distinguish “healthy,” “unhealthy,” “unknown,” and “insufficient evidence.” Missing monitoring data is not evidence of recovery.
- Keep remediation allowlisted, auditable, rate-limited, and manually controllable.
- Introduce machine learning only after there is useful labeled incident history and an evaluation plan.

## 2. Current architecture

```mermaid
flowchart LR
    Client --> Order[Order service]
    Order --> User[User service]
    Order --> Payment[Payment service]
    User --> Prom[Prometheus]
    Order --> Prom
    Payment --> Prom
    Detector[Anomaly detector] -->|PromQL| Prom
    RCA[Root-cause analyzer] -->|active anomalies| Detector
    RCA -->|PromQL evidence| Prom
    Controller[Recovery controller] -->|diagnoses| RCA
    Controller -->|postcondition query| Prom
    Controller -->|allowlisted /admin/failure clear| User
    Controller -->|allowlisted /admin/failure clear| Order
    Controller -->|allowlisted /admin/failure clear| Payment
    Prom --> Grafana[Grafana dashboard]
    Detector --> Prom
    RCA --> Prom
    Controller --> Prom
```

The application is three FastAPI services. The order service calls user and payment sequentially. Each service exports request/business metrics and `/health`; order also exports fixed-label dependency-call counts and latency. Prometheus scrapes every five seconds and retains seven days. The anomaly detector polls Prometheus every ten seconds and keeps anomaly state in memory. The root-cause analyzer polls the detector and Prometheus every ten seconds, ranks rule-based hypotheses, and keeps diagnosis state in memory. The recovery controller polls the analyzer every 15 seconds, applies seven policy gates, and creates proposals (dry-run by default); a human must call `POST /proposals/{id}/approve` before it clears an injected failure and verifies the result against Prometheus. Proposals and audit records are in memory. Grafana displays the metrics and bounded diagnosis signals. Local admin endpoints inject development failures; they are not production controls.

### Current component endpoints

| Component | Local address | Role |
| --- | --- | --- |
| User service | `http://localhost:8001` | User lookup |
| Order service | `http://localhost:8002` | Order creation and dependency calls |
| Payment service | `http://localhost:8003` | Payment authorization |
| Prometheus | `http://localhost:9090` | Metrics collection and query API |
| Grafana | `http://localhost:3000` | Provisioned overview dashboard |
| Anomaly detector | `http://localhost:8004` | `/health`, `/anomalies`, `/metrics` |
| Root-cause analyzer | `http://localhost:8005` | `/health`, `/diagnoses`, `/metrics` |
| Recovery controller | `http://localhost:8006` | `/health`, `/proposals`, `/proposals/{id}`, `/proposals/{id}/approve` (optional `approver`), `/kill-switch`, `/decisions`, `/audit`, `/metrics` |
| Incident recorder | `http://localhost:8007` | `/health`, `/incidents`, `/incidents/{id}`, `/incidents/{id}/review`, `/incidents/export`, `/metrics` (Phase 7); terminal helper `python -m incident_review` |

## 3. Technology stack

### Present in the project

- Python 3.12 container (`Dockerfile`)
- FastAPI `0.116.1`, Uvicorn `0.35.0`
- HTTPX `0.28.1` for service-to-service and monitoring API calls
- `prometheus-client` `0.22.1`
- Docker Compose for the local multi-service demo
- Prometheus `v2.54.1`, five-second scrape interval, seven-day retention
- Grafana `11.2.0`, provisioned Prometheus source and dashboard
- Pytest with async test support in the working environment; run with `python3 -m pytest -q`

Pin any new runtime dependency. Keep test-only dependencies separate from production runtime dependencies when the project adds a development requirements file.

### Do not add without a phase decision

No database, queue, Kubernetes, tracing collector, model-serving stack, external pager, or cloud dependency is currently required. Add these only when a phase has a concrete need, a local demo path, and acceptance criteria.

## 4. Repository layout

```text
.
├── AGENTS.md                         # Project rules; sources/ is read-only
├── README.md                         # Run instructions, endpoints, examples
├── MASTER_ROADMAP.md                 # This overview and continuation handoff
├── docs/                             # system and tech-stack guide, viva study guide, demo script, final report, future work
├── ml/                               # learned detector: data collection, training, model, comparison (iforest.1)
├── strategy/                         # strategy catalogue, twin simulation, ranking, calibration data
├── calibration/                      # live measurement, fitting, held-out validation, end-to-end runs, report generator
├── recovery_agent/                   # host-side container restart agent (three allowlisted containers)
├── requirements-dev.txt              # Pinned test dependencies
├── pytest.ini
├── .github/workflows/tests.yml       # Test-only CI
├── Dockerfile
├── docker-compose.yml                # Local service topology and settings
├── requirements.txt                  # Runtime Python dependencies
├── services/
│   ├── shared/                       # Metrics and development failure controls
│   ├── user/main.py                  # User service
│   ├── order/main.py                 # Orders and instrumented dependency calls
│   ├── payment/main.py               # Payment service
│   ├── anomaly_detector/main.py      # Phase 3 detector
│   ├── root_cause_analyzer/main.py   # Phase 4 read-only RCA
│   ├── recovery_controller/main.py   # Phase 5 guarded recovery
│   └── incident_recorder/main.py     # Phase 7 incident recorder and SQLite store
├── incident_review/                  # Phase 7 terminal helper for reviewing incidents
├── evaluation/                       # Phase 7 offline evaluation (scoring, baseline, `python -m evaluation`; never shipped)
├── simulator/                        # Phase 6 digital twin (never shipped in the image)
│   ├── world.py, metrics.py          # Tick engine and in-memory Prometheus stand-in
│   ├── harness.py, clock.py          # Real components on a virtual clock
│   ├── scenarios/*.toml              # 21 scenarios with [expect] blocks
│   ├── baselines/v1/                 # Checked-in baseline summaries
│   └── report.py, cli.py             # Reports and `python -m simulator`
├── monitoring/
│   ├── prometheus.yml
│   └── grafana/                      # Provisioning and dashboard JSON
├── tests/
│   ├── test_anomaly_detector.py, test_detector_recent_window.py
│   ├── test_recovery_controller.py, test_recovery_fixes.py
│   ├── test_root_cause_analyzer.py, test_order_service.py
│   ├── test_characterization.py + golden/   # Pins behaviour across refactors
│   ├── test_seams.py
│   └── test_simulator_*.py                  # World, harness, scenarios, reports, isolation
└── sources/                          # Synced reference files; treat as read-only
```

## 5. Eight-phase delivery plan

### Phase 1 — Service foundation — IMPLEMENTED

**Goal:** Establish a simple service flow that can demonstrate dependency failures.

**Delivered:** FastAPI user, order, and payment services; order calls user then payment; local development failure controls support HTTP 500, HTTP 503, and slow behavior.

**Completion bar:** Services start with Compose; successful and rejected orders work; dependency failures are observable without changing the basic APIs.

### Phase 2 — Observability baseline — IMPLEMENTED

**Goal:** Make service and business behavior measurable and visible.

**Delivered:** Prometheus metrics for request counts, durations, in-progress requests, business outcomes, target scrape health; provisioned Grafana overview; seven-day local metrics volume.

**Completion bar:** A user can create traffic, inject failures, inspect service metrics and dashboard state, and distinguish target scrape health from application behavior.

### Phase 3 — Rule-based anomaly detection — IMPLEMENTED

**Goal:** Identify sustained service symptoms without attempting automated repair.

**Delivered:** Prometheus polling; rules for target availability, 5xx rate, p95 latency, and order dependency failures; debounce and recovery windows; in-memory anomaly transitions; detector health and metrics; Grafana visibility.

**Current defaults:** Ten-second evaluation; 20-second open delay; 30-second recovery delay; 25% 5xx share with at least three requests over two minutes; one-second service p95; two dependency failure events.

**Completion bar:** Sustained injected failures open expected anomalies; one transient failure is debounced; recovery waits for a normal window; Prometheus failure marks detector unhealthy rather than resolving service anomalies.

### Phase 4 — Evidence-based root-cause analysis — IMPLEMENTED

**Goal:** Rank likely affected services/dependencies and present evidence, while leaving decisions to a person.

**Delivered:** Bounded dependency metrics from order to user/payment; root-cause analyzer; `/diagnoses`; evidence with PromQL, thresholds, time window and missing-data notes; confidence bands; unhealthy/stale state; Grafana hypothesis/evidence panels. User lookup 404 is counted as an expected dependency response.

**Current defaults:** Ten-second evaluation; two-minute evidence window; at least two calls and two failures; 50% dependency failure ratio; one-second dependency p95. State is in memory.

**Known limitation:** Aggregate metric correlation is not request-level proof. No-traffic or missing data should yield insufficient evidence. Analyzer does not take recovery actions.

**Completion bar:** Failure scenarios produce evidence-backed, appropriately uncertain hypotheses; zero traffic and monitoring loss are not called healthy; no recovery is triggered.

### Phase 5 — Guarded recovery controller — IMPLEMENTED (with known defects, see section 8)

**Delivered:** `services/recovery_controller` with an action registry of three allowlisted calls (`clear_payment_failure`, `clear_user_failure`, `clear_order_failure`, each `POST /admin/failure {"enabled": false}`); seven ordered policy gates (kill switch, healthy inputs, `diagnosed` status, confidence allowlist, cause-to-action mapping, no duplicate active proposal, cooldown); proposal lifecycle with expiry-bound approval; verification window against `up{job=...}`; audit log (last 200); bounded `rc_*` metrics. Defaults: dry-run on, kill switch off, `high` confidence only, 120 s approval expiry, 300 s cooldown, 60 s verify window. State is in memory. Design record: section 5A of this file.

**Original goal:** Turn only a small set of strong, approved diagnoses into bounded recovery actions.

**Suggested first slice:** A separate recovery controller consumes active diagnosis data and creates a proposed action. Start in dry-run mode. Require explicit human approval for every action. For the demo, prefer a narrowly scoped action such as clearing a known injected-failure state through an allowlisted development adapter. Do not mount the Docker socket or expose arbitrary shell/container commands.

**Work:**

1. Define an action registry with fixed action IDs, target services, preconditions, timeout, maximum attempts, cooldown, and expected postcondition.
2. Add policy checks: diagnosis type and confidence allowlist, action/service pairing, healthy controller inputs, no duplicate action, cooldown, and kill switch.
3. Add a read-only proposal API and a separate approval/execute path. Bind approval to a specific proposal ID and expiry so stale approvals cannot run.
4. Record proposal, approver, action, input diagnosis IDs, start/end time, result, and verification evidence in an audit record. Do not log secrets or raw request payloads.
5. After action, observe for a bounded verification window. Report `succeeded`, `failed`, or `unknown`; never claim success because a command returned zero alone.
6. Keep the controller disabled by default. Add deterministic tests for denied, approved, expired, duplicate, cooldown, kill-switch, timeout, and postcondition-failure paths.

**Acceptance:** Dry-run proposes but changes nothing. No action runs without valid approval. Only allowlisted actions execute. Repeated incidents respect cooldown. Audit records are complete. An unavailable detector/analyzer, ambiguous diagnosis, or failed verification blocks further action. Kill switch stops execution immediately.

**Out of scope:** Arbitrary commands, automatic restart of arbitrary containers, autonomous retries/rollbacks, credentials in config, production access.

**Acceptance gaps:** the registry still has no preconditions, timeout or maximum attempts per action. Closed since the original review: the approver is recorded as an unauthenticated claim (slice 7.1), a verification that fails is reported `failed` (F7), and a failed verification now holds the action until a human releases it or the incident ends (slice 7.6).

### Phase 6 — Digital twin and recovery simulation — IMPLEMENTED (optional slice 6.6 calibration not done; see section 5A)

**Goal:** Exercise incident and recovery policies against a safe model before applying them to the live demo.

**Delivered:** `simulator/` runs the real detector, analyzer and controller against a deterministic model of the three-service graph on a virtual clock, replacing only I/O. It has 21 TOML scenarios with expectations, a metric store with windowed `increase()` and p95, JSON and Markdown reports, a checked-in baseline, `python -m simulator {list,run,baseline,compare}` with `--set section.key=value` sweeps, and isolation tests (no network imports, network calls patched to raise, action adapter limited to `/admin/failure {"enabled": false}`). Everything it emits is labelled simulated. Slice notes and the full findings are in section 5A of this file.

**Use it:** `python -m simulator run` (reports go to the git-ignored `simulator/out/`), `python -m simulator compare` (fails on any drift from the baseline), `python -m simulator compare --set detector.alert_for_seconds=10` (what-if). A behaviour change must update the baseline deliberately with `python -m simulator baseline`.

**Limitations:** the twin never executes PromQL, so a wrong live query is invisible to it; p95 uses raw observations rather than histogram buckets; `increase()` has no edge extrapolation; evaluation phase offsets are fixed. Assert thresholds and ordering, not exact counts.

**Original plan notes:**

**Suggested model:** A small deterministic simulator of the current user → order → payment graph. Represent service availability, latency, error rates, dependency edges, detection delay, recovery action delay, cooldown, and expected postconditions. Keep the model separate from live services and use scenario definitions checked into the project.

**Work:**

1. Define a versioned topology/config model for the current three services and their dependency edges.
2. Create scenarios for clean baseline, user/payment unavailable, 500/503 responses, slow dependency, order-only fault, simultaneous failures, no traffic, and Prometheus/analyzer loss.
3. Replay detector/RCA and proposed recovery rules against scenario timelines; compare expected vs observed detections, diagnoses, and action decisions.
4. Report false actions, missed detection, detection/recovery time, and uncertainty. A scenario that lacks evidence must yield unknown/no action.
5. Add a dashboard or report comparing the incident timeline with decisions. Keep simulation output clearly marked as simulated.

**Acceptance:** Scenarios are repeatable with fixed inputs. Simulation cannot call live service/admin/recovery endpoints. High-risk or ambiguous scenarios never execute actions. Changes to thresholds or policies can be compared against a baseline scenario set.

**Out of scope:** A full replica of Docker, production traffic, or a self-modifying twin.

### Phase 7 — Incident history and evaluated intelligence — IMPLEMENTED (signed off by the owner 2026-12-17; see section 5A)

**Goal:** Record incidents durably, let a human confirm or correct the cause, measure diagnosis quality on fixed evaluation sets, and change rules only when the measurements justify it. "Learning" here means evaluated, human-reviewed rule changes, not online self-training.

**Delivered (slices 7.0 to 7.7, all merged):**
- **Live validation (7.0):** the controller's postcondition and liveness queries and the detector's recent-window queries were run against a real Prometheus in healthy, failing, recovering, no-traffic and stopped-container states; no query needed fixing. `scripts/validate_live_promql.sh` repeats the check.
- **Incident recorder (7.1, `services/incident_recorder`, port 8007):** read-only; polls the detector, analyzer and controller; stores versioned `incident.v1` records in SQLite (named volume) with a field allowlist, retention (500 incidents or 30 days) and no free text from other services. It never opens or closes an incident on unreadable sources and records the gap. The controller gained a claimed `approver` on approvals and a `/decisions` feed.
- **Versions and codes (7.2):** `RULES_VERSION` and a config hash on every anomaly, diagnosis and proposal and in `/health`; a stable `cause_code` on every analyzer hypothesis beside the unchanged display text.
- **Human review (7.3):** `POST /incidents/{id}/review` (cause code, helpful, action appropriate, reviewer, capped and filtered note), append-only history, `python -m incident_review {list,show,review}`, `GET /incidents/export?reviewed=true`.
- **Evaluation (7.4, `evaluation/`):** ground truth (`[[truth]]`) on every twin scenario, the real recorder running inside the twin, and `python -m evaluation {run,baseline,compare}` scoring top-1/top-2, time to correct, time wrong, missed detections, false incidents, confidence-band counts, abstention quality, unsafe proposals and a per-service breakdown. Checked-in synthetic baseline, compared exactly as a pytest test. Synthetic and reviewed sets are reported separately.
- **First evaluated rule change (7.5):** F12 fixed in `rca-rules.2` with a 15 s recent window; time wrong 180 s to 0, mean time to correct 48 s to 28 s, no metric worse. Promotion record in `evaluation/PROMOTIONS.md`.
- **Safety limits (7.6, `controller-rules.2`):** a failed verification holds the action until a human releases it (`POST /holds/{action_id}/release`) or the incident ends; at most three proposals per action per incident. Two new twin scenarios (23 now).
- **Dashboards (7.7):** eleven new Grafana panels for the controller and the recorder; the recorder is now scraped by Prometheus.

**Use it:** `python -m evaluation compare` (exact match against the baseline; says whether a metric got worse), `python -m evaluation compare --override detector.alert_for_seconds=10` (what-if), `python -m incident_review list`, `curl localhost:8007/incidents`. A rule change bumps `RULES_VERSION`, shows both the twin and the evaluation diff, and gets an entry in `evaluation/PROMOTIONS.md`; rollback is reverting the PR.

**Open at the end of the phase:**
- The two promotion entries (`rca-rules.2`, `controller-rules.2`) were merged by the assistant after CI and signed by the owner on 2026-12-17.
- Every published number comes from the synthetic set (the twin models only the faults it was given). The reviewed live set is empty until a person reviews real incidents, and a local demo yields few. No ML or LLM component was built: the gate in section 5A of this file was not met, because the rules reached 21 of 21 on the synthetic set with 0 s of wrong time, so there is no remaining error class to justify one.
- The recorder cannot record an incident while a source is unreadable (by design), so `analyzer_loss` shows as undetected in the evaluation, scored fairly through `abstain_ok`.
- Reviewer, approver and releaser names are claims, not identities; the review, hold-release and kill-switch endpoints are unauthenticated (a single admin token is planned in Phase 8 slice 8.2).
- Slice 6.6 (live calibration of twin counts) is still not done.
- One truth service per case: `simultaneous_failures` is scored on the user fault only.

**Out of scope (unchanged):** online self-training, autonomous threshold changes, numeric probability claims, model access to personal or payment data, authentication and Postgres (Postgres is future work; a single admin token is in Phase 8), concurrent incidents, a review web UI.

### Phase 8 — Closing the loop — COMPLETE (slices 8.0 to 8.7; see section 5A)

**Why re-planned:** the project is a B.Tech final year project, delivered as a submission, a live demo and a viva; it will not be deployed. The first Phase 8 plan (production hardening) was replaced on 2026-12-17 by a plan that completes the loop in the project's design document.

**Goal:** Observe → detect with a *learned* model → diagnose → simulate candidate recovery strategies in the digital twin → decide → recover with a real container action → verify → compare the twin's prediction with reality.

**Owner requirements:** real container restart is required; Grafana is the dashboard; fault priority is crash, error, latency, dependency failure, CPU (memory pressure last, optional); one admin (multi-user is future work); no PostgreSQL or API gateway (future work).

**Slices (one branch and PR each, prefix `phase8/`, each ending with a demo step):**
- **8.0 Entry gate:** owner signs the two `evaluation/PROMOTIONS.md` entries (done 2026-12-17) and confirms D19–D28 (done 2026-12-17, including D21, real container restarts).
- **8.1 New fault types and metrics (done):** crash, CPU and memory faults added (latency and error already existed), visible in Prometheus and Grafana; CPU and memory twin modelling moved to 8.4.
- **8.2 Recovery agent and real restart (done):** a host-side process that can restart exactly three allowlisted containers, one verb, behind an admin token, audited, rate-limited, dry-run-aware; `restart_<service>` actions in the controller.
- **8.3 Learned detector (done):** Isolation Forest trained on healthy demo traffic (`iforest.3`, two forests per service), run beside the rule detector, compared with it per fault type (detection, false positives, MTTD).
- **8.4 Strategy registry and twin action models (done):** several candidate strategies per fault (clear, restart, wait, shed load, throttle, fail fast) with documented trigger, rule, execution and verification.
- **8.5 Twin-driven strategy selection (done):** the twin simulates every candidate, scores and ranks them with an explained score; the winner goes to the existing guarded controller (`controller-rules.4`).
- **8.6 Calibration and simulation-to-reality (done):** the twin's models fitted to live measurements; every real recovery records predicted vs measured results.
- **8.7 Grafana, demo and close-out (done):** panels for the loop, `docs/DEMO.md`, `docs/FUTURE_WORK.md`, final evaluation report.

**Acceptance (summary; full list in section 5A of this file):** every required fault is detected and recovered live; a crashed service is recovered by a real approved container restart; the recovery agent can do nothing else; the Isolation Forest runs live and is compared with the rules; the twin ranks strategies and different faults pick different winners; the twin is calibrated and its prediction error reported; unsafe actions stay 0.

**Out of scope:** any production claim, authentication beyond one admin token, TLS, backup/restore, Kubernetes, PostgreSQL, API gateway, React frontend, arbitrary commands or any Docker verb other than restart, online self-training, concurrent incidents.

## 5A. Process record for Phases 3 to 8

The separate plan files `PHASE3_PLAN.md` to `PHASE8_PLAN.md` were removed on 2026-12-22 and their process is recorded here. They remain in git history (for example `git show 0dd647f:PHASE8_PLAN.md`, where `0dd647f` is a commit that still contained them).

**Working rules used throughout:** one branch and one pull request per slice (`phase6/…`, `phase7/…`, `phase8/…`); CI (`pytest`) green before merge and `main` always green; a plan box is ticked only when the slice is implemented, tested and merged, and a short slice note is added; every behaviour change updates the twin baseline (and from Phase 7 the evaluation baseline) deliberately, with the diff reviewed; dry-run, human approval, kill switch and the allowlist are never weakened.

### Phase 3 — Anomaly detection (rules)
1. Define rules, thresholds, windows and minimum traffic, with example PromQL for normal, failure, recovery and no-traffic cases; thresholds come from environment variables.
2. Implement `services/anomaly_detector`: bounded Prometheus client, 10 s evaluation, debounce (20 s) before opening an anomaly, 30 s of normal before resolving, stable anomaly identity (rule + service), in-memory state, `/health`, `/anomalies`, `/metrics`. A Prometheus failure makes the detector unhealthy and is never treated as recovery.
3. Signals: target unavailable (`up == 0`), 5xx ratio, p95 latency, and dependency failures from the order service. Zero traffic never raises an error-rate or latency anomaly.
4. Add to Compose, scrape its metrics, add Grafana panels, demonstrate (clean baseline, 500, 503, slow, recovery, Prometheus loss) and tune.
Acceptance: sustained faults open the right anomaly; a single blip does not; anomalies resolve only after the recovery window; no remediation exists.

### Phase 4 — Evidence-based root-cause analysis
1. Instrument order-service dependency calls: `dependency_requests_total{caller,dependency,operation,outcome}` and a duration histogram, with a fixed small outcome set (`success`, `http_error`, `timeout`, `connection_error`) and no identifiers in labels; each call counted exactly once.
2. Write transparent rules: dependency outage (failures plus target down), dependency degradation, caller-side issue, multiple affected services (report shared/uncertain), insufficient evidence.
3. Implement `services/root_cause_analyzer` (read-only `/diagnoses`): ranked hypotheses with confidence band (`high`/`medium`/`low`, never a probability), evidence (PromQL, window, observed value, threshold), and missing-data notes. Defaults: 2 m evidence window, 2 dependency failures, at least 2 calls, 50% failure ratio, 1 s dependency p95.
4. Integrate Compose and Grafana, demonstrate user, payment and order faults, no-traffic and monitoring loss.
Acceptance: the right dependency leads when evidence supports it; an order-service fault is not blamed on a healthy dependency; missing data gives "insufficient evidence", never "healthy".

### Phase 5 — Guarded recovery controller
1. Action registry of three allowlisted calls (`clear_payment_failure`, `clear_user_failure`, `clear_order_failure`, each `POST /admin/failure {"enabled": false}`).
2. Seven ordered policy gates: kill switch off, healthy inputs, status `diagnosed`, confidence in the allowlist (default `high`), cause maps to an action, no duplicate active proposal, cooldown elapsed.
3. Proposal lifecycle: `pending` (or `dry_run`) -> human `POST /proposals/{id}/approve` -> `approved` (expires after 120 s) -> `executing` -> verification window (60 s) -> `succeeded`/`failed`/`unknown`.
4. Defaults: dry-run on, kill switch off, 15 s evaluation, 300 s cooldown; all `RC_*` settings in Compose; bounded `rc_*` metrics; audit log (last 200); state in memory.
Out of scope then: Docker access, arbitrary commands, retries, credentials.

### Phase 6 — Digital twin and recovery simulation
1. **6.-1 Setup:** Python 3.12 venv on pinned versions, `requirements-dev.txt`, `pytest.ini`, minimal GitHub Actions test workflow (D6), fix F9.
2. **6.0 Seams (no behaviour change):** characterization goldens written first, injectable `Clock`, detector split into `collect_signals()` and pure `compute_checks()`, frozen `DetectorConfig`/`AnalyzerConfig`/`ControllerConfig`.
3. **6.1 World model:** `simulator/` package (outside `services/`, never shipped), 1 s tick, sequential order -> user -> payment calls, metric store with scrape-sampled counters, windowed `increase()` and p95, `up` stays 1 for injected failures and 0 only for a stopped container.
4. **6.2 Harness:** the REAL detector, analyzer and controller run on a virtual clock; only I/O is replaced; scripted `approve_at` stands in for the human; the action adapter can only do `/admin/failure {"enabled": false}` on the in-memory world.
5. **6.3 Scenarios:** TOML scenarios with `[expect]` blocks (outcomes `pass`, `fail`, `known_failure`, `unexpected_pass`); a mismatch is recorded as a finding, never adjusted away.
6. **6.4 Reports and isolation:** JSON/Markdown reports labelled `"simulated": true`, checked-in baseline, `python -m simulator {list,run,baseline,compare}` with `--set` sweeps, determinism test and a no-network isolation test.
7. **6.5 Fix what the twin found**, one failing scenario per fix, baseline updated deliberately:

| ID | Defect | Fix |
| --- | --- | --- |
| F1 | Dry-run proposed on every evaluation, unbounded list | Dry-run counts as active, closes when the diagnosis is gone, retention of 200 |
| F2 | Pending proposals never expired | Expiry sweep covers `pending` |
| F3 | Verification passed on first poll because `up` stays 1 | Application-level postcondition: target 5xx ratio 0 over 30 s plus a separate `up` query |
| F4 | Injected failures give `medium`, allowlist is `high`, so no proposal | Decision D8: the demo and docs were wrong; allowlist unchanged |
| F5 | Kill switch read once at import | Runtime `GET/POST /kill-switch` |
| F6 | A user-service anomaly could lead with a payment cause | Hypotheses built only for dependencies in scope |
| F7 | Verification timeout always `unknown` | `failed` if observed not holding, `unknown` only if unobservable |
| F8 | Execution task could be garbage-collected | `Controller.spawn()` keeps a reference |
| F9 | 502 detail leaked the dependency URL (user ID) | Generic message |
| F10 | A 10 s burst kept an anomaly open about 140 s | Extra 15 s recent-window gate (`RECENT_WINDOW`), chosen by sweeping 10/15/20/30 s |
| F11 | Analyzer drifted to the wrong service while anomalies drained | Same recent-window gate; recovery 150 s -> 60 s |
| F12 | About 20 s of `local_behavior:order-service` at onset | Fixed in Phase 7 slice 7.5 (`rca-rules.2`) |

Decisions: D1 extract pure functions; D2 fix findings after the twin; D3 no simulation dashboard; D4 1 s tick; D5 TOML scenarios; D6 minimal CI now; D7 one branch and PR per slice; D8 F4 fixed in docs only. Slice 6.6 (optional live calibration) was superseded by Phase 8 slice 8.6. Limitation kept: the twin never executes PromQL, so live Compose checks cover query correctness.

### Phase 7 — Incident history and evaluated intelligence
1. **7.0 Entry gate:** validate the controller and detector PromQL against a real Prometheus (healthy, injected 503, stopped container); no fix was needed.
2. **7.1 Incident recorder:** `services/incident_recorder`, SQLite on a volume, schema `incident.v1`, one open incident at a time (overlapping anomalies join it; closes after a 60 s quiet period), allowlisted fields, retention 500 incidents or 30 days; the controller records the `approver` (a claim).
3. **7.2 Version stamps:** `RULES_VERSION` and a config hash on every anomaly, diagnosis and proposal; analyzer `cause_code` (for example `dependency_degraded:payment-service`).
4. **7.3 Human review:** `POST /incidents/{id}/review`, label history kept, `python -m incident_review` helper, export of the reviewed set.
5. **7.4 Evaluation:** `[truth]` blocks on every scenario (`cause_code`, `from`, `until`, `abstain_ok`), `evaluation/` package with top-1/top-2, time wrong, time to correct, missed detections, false incidents, confidence-band tables, abstention quality and unsafe proposals, checked-in baseline and a CI `compare`.
6. **7.5 Rule-change procedure (used for every later rules bump):** branch that bumps `RULES_VERSION`; run `python -m simulator compare` and `python -m evaluation compare`; promote only if unsafe proposals, abstention quality and per-service top-1 do not regress and the targeted metric improves; a human reviews; log it in `evaluation/PROMOTIONS.md`; rollback is a revert (D14). First candidate was F12 (`rca-rules.2`): time wrong 180 s -> 0 s.
7. **7.6 Safety limits:** a failed verification holds the action until a human releases it or the incident ends; at most 3 proposals per action per incident (`controller-rules.2`).
8. **7.7 Close-out:** Grafana panels for `rc_*` and the recorder, docs updated.
Decisions D9 fix F12; D10 SQLite; D11 recorder is a separate read-only service; D12 one open incident; D13 HTTP API plus terminal helper; D14 rollback by revert; D15 no ML/LLM unless an evaluation gate is met (superseded by D20); D16 safety limits in Phase 7; D17 retention and redaction; D18 same workflow as D7.
The ML/LLM gate (shadow mode only, bounded fields, never approves or ranks actions) was not met in Phase 7 because the rules scored 21 of 21 with 0 s wrong time.

### Phase 8 — Closing the loop
Goal: Observe -> Detect (learned) -> Diagnose -> Simulate strategies in the twin -> Decide -> Recover (real restart) -> Verify -> Compare prediction with reality, on the local demo stack only (no production claim).
- **8.0 Gate:** owner signs the two Phase 7 promotions and confirms D19-D28.
- **8.1 Faults:** crash (Compose `restart: "no"`), CPU burn and memory growth through `/admin/failure`, auto-ending after `max_duration_seconds`; Grafana CPU and memory panels.
- **8.2 Recovery agent:** host-side `recovery_agent/` (not a container, no Docker socket in any container): one operation `POST /restart/{service}` for exactly `user-service`, `order-service`, `payment-service`, fixed argument list, no shell, admin token, one restart per service per 30 s, audit log, own kill switch; controller gets `restart_<service>` actions (`controller-rules.3`); admin token now guards approve, kill switch and hold release.
- **8.3 Learned detector:** `services/ml_detector` (port 8008), scikit-learn Isolation Forest trained only on healthy traffic, per-service models with request rate, error ratio, p95, CPU, memory and dependency failure features, threshold from healthy scores, same debounce and anomaly shape tagged `source: isolation_forest`. Versions: `iforest.1` (all features), `iforest.2` (adds a resource forest), `iforest.3` (3 h of healthy data, thresholds at least 1.05x the highest calibration score, and a memory envelope check at 1.5x the highest healthy value). Live comparison against the rules is in `ml/reports/live_comparison.md`.
- **8.4 Strategies:** catalogue of clear, restart, wait, shed load, throttle and fail fast (bounded, auto-expiring `GET/POST /admin/mitigation`), twin action models, analyzer CPU/memory causes from the learned detector (`rca-rules.3`).
- **8.5 Twin-driven selection:** classify the fault, simulate every candidate for a 180 s virtual horizon, rank by a fixed weighted score of recovery time, failed requests and risk (D23; failure to restore health ranks last; "wait" always a candidate), propose the winner through all unchanged gates (`controller-rules.4`).
- **8.6 Calibration:** live runs per fault and strategy fit the action models (`fitted.1`), every recovery records the twin's prediction beside the measured result, held-out repetition reported (`calibration/report.md`).
- **8.7 Close-out:** Grafana loop panels, default password removed, `docs/DEMO.md`, `docs/FUTURE_WORK.md`, `docs/FINAL_REPORT.md`.
- **Follow-ups 8.3c-8.3e:** memory envelope check, retraining as `iforest.3`, and end-to-end runs recovering 12 of 12 injected faults.
Fault priority order (owner): crash, error burst, latency, dependency failure, CPU, memory.
Decisions D19 scope is the local demo; D20 Isolation Forest beside the rules; D21 restart only through the host-side agent; D22 one model per service; D23 fixed weighted score; D24 memory included; D25 no PostgreSQL or gateway; D26 single admin token; D27 dry-run, approval, kill switch, holds, caps, one-incident model unchanged; D28 owner reviews every `RULES_VERSION` bump.

## 6. Target architecture evolution

Phase 7 (incident recorder, human review and offline evaluation) is implemented; Phase 8 (section 5A of this file) adds a learned detector, twin-driven strategy selection and a narrow real-restart path, once the owner confirms it:

```mermaid
flowchart LR
    Services[User / Order / Payment] --> Telemetry[Metrics and bounded events]
    Telemetry --> Prom[Prometheus]
    Prom --> Detector[Anomaly detector]
    Detector --> RCA[Evidence-based RCA]
    RCA --> Recovery[Recovery proposal/controller]
    Recovery --> Approval[Human approval + policy gate]
    Approval --> Adapter[Allowlisted action adapter]
    Adapter --> Services
    Scenarios[Digital twin/scenario runner] --> Detector
    Scenarios --> RCA
    Scenarios --> Recovery
    Detector --> Store[Incident recorder + store]
    RCA --> Store
    Recovery --> Store
    Reviewer[Human review] --> Store
    Store --> Intelligence
    Scenarios --> Intelligence
    Grafana[Grafana] --> Prom
    Intelligence[Offline evaluation / reviewed learning] --> RCA
```

This is a future sketch, not current code. The simulator must not reach live action adapters. The intelligence/evaluation path must not bypass approval.

## 7. Handoff instructions for the next coding assistant

- Start by reading `AGENTS.md`, this file, `README.md` and section 5A of this file (the process record for Phases 3 to 8).
- Treat all files under `sources/` as read-only. They may be refreshed from the ChatGPT project mirror.
- The workspace is `/Users/naurinnizar/final_year/p5`, a Git repository (branch `main`, remote `origin` at `irfan28nizar/ai-based-self-healing`). Confirm the path and Git state before assuming either.
- Preserve Phases 1–5. Do not rebuild them just because the next workspace or assistant is new.
- Before coding, inspect the actual tree and current tests.
- Phases 1–7 are implemented (see section 5A). Phase 7's live PromQL validation is done; the optional former slice 6.6 calibration is not. Phase 8 is recorded in section 5A; its slice 8.0 (owner sign-off of the two `evaluation/PROMOTIONS.md` entries and confirmation of decisions D19–D28) must happen before any Phase 8 code. A PR that bumps any `RULES_VERSION` is merged by the owner, not the assistant (D28, proposed). Tick plan boxes only when a slice is implemented, tested and merged. Keep dry-run/default-off behavior. Do not add arbitrary command execution or mount the Docker socket into any container. The one exception, if the owner confirms D21, is the host-side recovery agent that can restart exactly three allowlisted containers (section 5A of this file). Never let the simulator call live services or the agent.
- Use a Python 3.12 virtual environment (`python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt`); the system Python is 3.9.6. Work on one branch and PR per slice; CI must pass before merging.
- Run `.venv/bin/python -m pytest -q` after code changes. The last recorded run had 341 passing tests; update this baseline if tests or behavior change. Characterization goldens (`UPDATE_GOLDEN=1`) and the simulator baseline are regenerated only deliberately, with the diff reviewed.
- Mark planned decisions, assumptions, and risks clearly. Update this roadmap and README when a phase is completed.

## 8. Known defects and open work

F1–F11 were fixed in Phase 6 (each driven by a failing twin scenario; see the slice notes in section 5A of this file) and F12 in Phase 7 slice 7.5. Statuses below.

| ID | Defect | Location |
| --- | --- | --- |
| F1 | Dry-run creates a new proposal on every 15 s evaluation (gate 6 ignores `dry_run`); proposals dict is unbounded. **Fixed in slice 6.5.** Dry-run proposals count as active, close with their incident, and memory is bounded. | `recovery_controller/main.py` gate 6 |
| F2 | An unapproved `pending` proposal is never expired and blocks new proposals for that action. **Fixed in slice 6.5.** Unapproved proposals now expire. | `evaluate()` expiry sweep checks only `approved` |
| F3 | Verification uses `up == 1`, which injected failures never change, so it passes on the first poll. **Fixed in slice 6.5.** Verification needs the target's 5xx ratio 0 over 30 s and `up` 1; live PromQL not yet validated. | `ACTION_REGISTRY` postconditions |
| F4 | Injected failures yield `medium` confidence; the default allowlist is `high`, so the README demo creates no proposal. **Resolved by decision D8:** defaults kept; README demo and compose comment corrected. | analyzer vs `RC_ALLOWED_CONFIDENCE` |
| F5 | `RC_KILL_SWITCH` is read once at import, so it cannot be flipped without a restart. **Fixed in slice 6.5.** `POST /kill-switch` at runtime, audited. | module-level constant |
| F6 | Each service's diagnosis includes hypotheses for every dependency, so a user-service anomaly can lead with "payment-service is failing", and the controller would propose the payment action. **Fixed in slice 6.5.** Leaf-service diagnoses only consider their own evidence. | `root_cause_analyzer/main.py` `make_diagnosis` |
| F7 | A verification timeout is reported `unknown`, never `failed`. **Fixed in slice 6.5.** `failed` vs `unknown` distinguished. | `Controller.execute` |
| F8 | The task that runs an approved action is not retained and can be garbage-collected. **Fixed in slice 6.5.** `Controller.spawn` retains tasks. | `approve_proposal` |
| F9 | Order-service 502 detail echoes the dependency URL, which contains the user ID. **Fixed in slice 6.-1.** | `order/main.py` |
| F10 | A 10 s failure burst kept a dependency anomaly open for about 140 s because rules used only a 2 m window, defeating the 20 s debounce. **Fixed in slice 6.5** with a 15 s recent-window gate. | detector rules |
| F11 | After a fault clears, anomalies lingered and the analyzer drifted to `order-service local behavior`. **Fixed in slice 6.5** (recovery now about 60 s instead of 150 s). | detector rules |
| F12 | For about 20 s at onset the analyzer reported `order-service local behavior` (low) while a dependency was already failing, because its 2 m failure ratio is diluted by healthy pre-fault traffic (it affected user-service faults too). **Fixed in Phase 7 slice 7.5** (`rca-rules.2`, 15 s recent window): time wrong 180 s -> 0 on the synthetic set; signed off by the owner 2026-12-17. | `make_diagnosis` |

Other open work (most is scheduled in section 5A of this file: live PromQL in 7.0, approver in 7.1, verification hold and re-proposal cap in 7.6, `rc_*` panels in 7.7, F12 in 7.5): the live PromQL was validated in slice 7.0; a failed verification now holds the action until a human releases it or the incident ends (slice 7.6); the approver is captured only as an unauthenticated claim (slice 7.1); the action registry has no preconditions, timeout or attempt limit (strategies and preconditions planned in Phase 8 slices 8.4 and 8.5); `POST /kill-switch` is unauthenticated (a single admin token is planned in Phase 8 slice 8.2); an unattended incident is now capped at three proposals per action (slice 7.6); no tests for the user and payment services; the `rc_*` and `rec_*` Grafana panels were added in slice 7.7.

### Copy-ready continuation prompt

> Continue the AI-Based Self-Healing System from this workspace. First read `AGENTS.md`, `MASTER_ROADMAP.md`, `README.md`, `docs/SYSTEM_AND_TECH_STACK.md`, section 5A of this file (slice notes live there) and `evaluation/PROMOTIONS.md`. Phases 1–8 are implemented: do not rebuild them; treat `sources/` as read-only. The `PROMOTIONS.md` entries for `rca-rules.3`, `controller-rules.4` and the `fitted.1` calibration still need the owner's signature or a revert. Inspect the current files and tests before changing anything. Use the twin (`python -m simulator compare`) and `python -m evaluation compare` to evidence any behaviour change, one branch and PR per slice; any change to a `RULES_VERSION` needs a `PROMOTIONS.md` entry and the owner's review. Never add arbitrary command execution or put the Docker socket in a container; the only Docker action allowed is restart of three allowlisted containers through the host-side recovery agent. Never let the simulator, strategy or evaluation packages reach live services. Remaining work is in `docs/FUTURE_WORK.md`. Run `.venv/bin/python -m pytest -q` (Python 3.12) after changes and report changed files, behavior, test results and remaining risks.
