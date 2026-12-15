# AI-Based Self-Healing System — Master Roadmap and Handoff

**Purpose:** This is the single starting document for anyone continuing the project. It records the current implementation, architecture, repository layout, technology choices, eight-phase roadmap, boundaries, and a copy-ready continuation prompt.

**Status at handoff (updated 2026-12-15):** Phases 1–6 are implemented in the local demo (Phase 6 except the optional live calibration, slice 6.6). The latest recorded test run was `python -m pytest -q` with **131 passed** on Python 3.12 with the pinned versions, and CI runs the same suite on every push and pull request. Phase 7 and 8 below are a proposed direction, not approved requirements; confirm scope before building them. Eleven defects found by the twin or the Phase 5 review were fixed; F12 (analyzer onset lag) and an unvalidated-PromQL risk remain open (section 8).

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
| Recovery controller | `http://localhost:8006` | `/health`, `/proposals`, `/proposals/{id}`, `/proposals/{id}/approve`, `/audit`, `/metrics` |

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
├── PHASE3_PLAN.md                    # Historical Phase 3 design/acceptance plan
├── PHASE4_PLAN.md                    # Phase 4 scope and implementation record
├── PHASE5_PLAN.md                    # Phase 5 guarded recovery design and record
├── PHASE6_PLAN.md                    # Phase 6 digital twin plan, progress ticks and slice notes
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
│   └── recovery_controller/main.py   # Phase 5 guarded recovery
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

**Delivered:** `services/recovery_controller` with an action registry of three allowlisted calls (`clear_payment_failure`, `clear_user_failure`, `clear_order_failure`, each `POST /admin/failure {"enabled": false}`); seven ordered policy gates (kill switch, healthy inputs, `diagnosed` status, confidence allowlist, cause-to-action mapping, no duplicate active proposal, cooldown); proposal lifecycle with expiry-bound approval; verification window against `up{job=...}`; audit log (last 200); bounded `rc_*` metrics. Defaults: dry-run on, kill switch off, `high` confidence only, 120 s approval expiry, 300 s cooldown, 60 s verify window. State is in memory. Design record: `PHASE5_PLAN.md`.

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

**Acceptance gaps (not yet met):** the audit record does not capture the approver; the registry has no preconditions, timeout or maximum attempts; a failed verification does not block further action beyond the cooldown; `failed` is only reported when the HTTP call fails, never when verification fails.

### Phase 6 — Digital twin and recovery simulation — IMPLEMENTED (optional slice 6.6 calibration not done; see `PHASE6_PLAN.md`)

**Goal:** Exercise incident and recovery policies against a safe model before applying them to the live demo.

**Delivered:** `simulator/` runs the real detector, analyzer and controller against a deterministic model of the three-service graph on a virtual clock, replacing only I/O. It has 21 TOML scenarios with expectations, a metric store with windowed `increase()` and p95, JSON and Markdown reports, a checked-in baseline, `python -m simulator {list,run,baseline,compare}` with `--set section.key=value` sweeps, and isolation tests (no network imports, network calls patched to raise, action adapter limited to `/admin/failure {"enabled": false}`). Everything it emits is labelled simulated. Slice notes and the full findings are in `PHASE6_PLAN.md`.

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

### Phase 7 — Incident history and evaluated intelligence — PROPOSED

**Goal:** Use reviewed incident outcomes to improve diagnosis quality without weakening safety.

**Prerequisite:** Phases 3–6 have stable signals, scenario coverage, and a human review process. Do not introduce ML merely because this is an AI project.

**Work:**

1. Add a durable incident record for anomaly transitions, evidence snapshots, ranked hypotheses, human-confirmed cause, action decisions, and outcomes. Define retention and redaction rules first.
2. Add a human feedback path to label diagnosis helpful/unhelpful and confirm or correct a cause. Keep labels separate from metric labels.
3. Build offline evaluation sets from simulated scenarios and reviewed incidents. Measure top-1/top-k cause accuracy, calibration by confidence band, false positive rate, abstention quality, and regression across services.
4. First improve deterministic rules and threshold tuning from the data. If an ML or LLM assistant is later justified, run it in shadow mode and require evidence citations; it may not approve or execute recovery.
5. Version rules/models and record which version produced each diagnosis. Support rollback to the last accepted version.

**Acceptance:** No adaptive rule/model is promoted without passing the fixed evaluation set and human review. The system can abstain. Diagnosis evidence remains inspectable. Recovery authorization remains separate from learned suggestions.

**Out of scope:** Online self-training, autonomous threshold changes, numeric “probability” claims without calibration, model access to personal or payment data.

### Phase 8 — Production readiness and broader operations — PROPOSED

**Goal:** Decide whether the system is safe and maintainable beyond a local demo; harden it only for an explicitly chosen deployment target.

**Work:**

1. Select target environment, service ownership, threat model, SLOs, data retention, and recovery authority before selecting infrastructure.
2. Add authentication and role-based authorization to diagnosis, approval, and execution endpoints; protect admin/failure controls and remove demo credentials.
3. Replace in-memory state with a durable store where required. Define backup, restore, schema migration, retention, and audit tamper-resistance.
4. Add bounded retries, circuit breakers, rate limits, concurrency limits, graceful shutdown, readiness/liveness semantics, and dependency timeout budgets.
5. Define monitoring for the monitoring system itself, alerts for detector/analyzer/controller unavailability, and incident runbooks.
6. Add CI for lint/type checks, unit/integration tests, container build and security scanning; pin images and dependencies; document software updates and rollback.
7. Add deployment-specific secrets handling, network boundaries, TLS, resource limits, backup/restore test, staged rollout, and rollback plan.
8. Expand beyond the three-service graph only through versioned topology and service onboarding rules; keep cardinality and action policies bounded.

**Acceptance:** A documented threat model and operational owner exist. Unauthenticated users cannot diagnose sensitive data or trigger actions. Recovery, audit, backup/restore, rollback, service-loss, and monitoring-loss procedures are tested in the chosen environment. No demo password/default admin credential remains.

**Out of scope:** Choosing Kubernetes/cloud products before deployment requirements are agreed; claiming production readiness based on local Compose tests.

## 6. Target architecture evolution

Phases 7–8 may add the remaining components (store, offline evaluation, authentication), in order and only when accepted:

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
    RCA --> Store[Incident history / audit store]
    Recovery --> Store
    Grafana[Grafana] --> Prom
    Intelligence[Offline evaluation / reviewed learning] --> RCA
```

This is a future sketch, not current code. The simulator must not reach live action adapters. The intelligence/evaluation path must not bypass approval.

## 7. Handoff instructions for the next coding assistant

- Start by reading `AGENTS.md`, this file, `README.md`, `PHASE5_PLAN.md`, and `PHASE6_PLAN.md`.
- Treat all files under `sources/` as read-only. They may be refreshed from the ChatGPT project mirror.
- The workspace is `/Users/naurinnizar/final_year/p5`, a Git repository (branch `main`, remote `origin` at `irfan28nizar/ai-based-self-healing`). `PHASE6_PLAN.md` is not yet committed. Confirm the path and Git state before assuming either.
- Preserve Phases 1–5. Do not rebuild them just because the next workspace or assistant is new.
- Before coding, inspect the actual tree and current tests.
- Phase 6 is implemented. Before Phase 7, run the live Compose stack once to validate the PromQL the twin cannot check (the controller's F3 postcondition and the detector's recent-window queries) and optionally complete slice 6.6. Keep dry-run/default-off behavior. Do not add Docker socket access or arbitrary command execution, and never let the simulator call live services.
- Use a Python 3.12 virtual environment (`python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt`); the system Python is 3.9.6. Work on one branch and PR per slice; CI must pass before merging.
- Run `.venv/bin/python -m pytest -q` after code changes. The last recorded run had 131 passing tests; update this baseline if tests or behavior change. Characterization goldens (`UPDATE_GOLDEN=1`) and the simulator baseline are regenerated only deliberately, with the diff reviewed.
- Mark planned decisions, assumptions, and risks clearly. Update this roadmap and README when a phase is completed.

## 8. Known defects and open work

F1–F11 were fixed in Phase 6 (each driven by a failing twin scenario; see the slice notes in `PHASE6_PLAN.md`). Statuses below.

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
| F12 | For about 20 s at onset the analyzer reports `order-service local behavior` (low) while payment is already failing, because its 2 m failure ratio is diluted by healthy pre-fault traffic. Open; recorded in the twin as the known-failure scenario `onset_misattribution`. | `make_diagnosis` |

Other open work: the live PromQL (F3 postcondition, detector recent-window queries) has never run against a real Prometheus; a failed verification does not block further action beyond the cooldown; the audit record still does not capture the approver; the action registry has no preconditions, timeout or attempt limit; `POST /kill-switch` is unauthenticated (Phase 8); an unattended incident re-proposes after every expiry; no tests for the user and payment services; no Grafana panels for `rc_*` metrics.

### Copy-ready continuation prompt

> Continue the AI-Based Self-Healing System from this workspace. First read `AGENTS.md`, `MASTER_ROADMAP.md` (especially section 8), `README.md`, and `PHASE6_PLAN.md` (slice notes). Preserve the implemented Phases 1–6 and treat `sources/` as read-only. Inspect the current files and tests before changing anything. Phase 6 (digital twin) is done except optional live calibration. Next: validate the new PromQL against a live Compose run, decide F12, then confirm Phase 7 scope with the owner before building it. Use the twin (`python -m simulator compare`) to evidence any behaviour change, one branch and PR per slice. Never add arbitrary command execution or Docker socket access, and never let the simulator reach live services. Run `.venv/bin/python -m pytest -q` in a Python 3.12 environment after changes and report changed files, behavior, test results, and remaining risks.
