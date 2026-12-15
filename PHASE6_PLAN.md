# Phase 6 Plan: Digital Twin and Recovery Simulation

**Status:** Scope and decisions D1-D7 confirmed by the owner on 2026-12-15 (D8 recorded during slice 6.5). Slices 6.-1 to 6.5 are implemented and merged; 6.6 (optional live calibration) is not done. Open: F12 (recorded exception awaiting an owner decision) and the unvalidated live PromQL.

**Progress convention:** a box is ticked (`[x]`) only once that step is implemented,
its tests pass, and (for slices) its PR is merged. Never tick ahead of the work.
`[ ]` = not done. Keep this file as the single source of progress for Phase 6.

## 1. Goal

Exercise the detector, analyzer, and recovery controller against a safe,
deterministic model of the `user -> order -> payment` graph, so that thresholds
and policies can be tested and compared without touching the live stack.

The twin answers questions the live demo cannot answer repeatably:

- Does a given fault open the expected anomaly, produce the expected diagnosis,
  and lead to the expected controller decision?
- How long do detection, diagnosis, proposal, and recovery take?
- Does the system ever act when it should abstain?
- What changes if a threshold or policy is edited?

Phase 6 changes no live behaviour. The simulator is a separate package that
reuses the real decision logic and replaces only the world around it.

## 2. Inputs from the Phase 5 review

A read-through and probe of the Phase 5 code found the following. They matter
here because the twin should expose each one as a failing scenario before it is
fixed (see slice 6.5).

| # | Finding | How the twin shows it |
| --- | --- | --- |
| F1 | Dry-run creates a new proposal on every 15 s evaluation (gate 6 ignores `dry_run`), and the proposals dict is unbounded. | `dry_run_incident` expects exactly 1 proposal per incident. |
| F2 | An unapproved `pending` proposal is never expired by the sweep (it only checks `approved`), so it blocks new proposals for that action indefinitely. | `pending_expires` expects a fresh proposal after expiry. |
| F3 | Verification uses `up{job=...} == 1`, but injected failures keep `/metrics` reachable, so `up` is already 1 and verification passes on the first poll. | `payment_injected_503_cleared` should distinguish "fixed" from "still failing". |
| F4 | Injected failures never take `up` to 0, so the analyzer gives `medium` confidence while the controller allowlist defaults to `high`. The README demo produces no proposal. | `payment_injected_503` documents the gap as an expected "denied: confidence_medium". |
| F5 | `RC_KILL_SWITCH` is read once at import, so it cannot take effect "without a restart". | `kill_switch_flip` (runtime flip) expects execution to stop. |
| F6 | Each service's diagnosis includes dependency hypotheses, so a `user-service` anomaly can lead with "payment-service is failing", and the controller would propose the payment action. | `user_anomaly_wrong_attribution` expects no cross-service action. |
| F7 | A verification timeout is reported `unknown`, never `failed`, even when Prometheus keeps returning a wrong value. | `verification_timeout_reports_failed`. |
| F8 | The task that runs an approved action is not retained and can be garbage-collected mid-run. | Unit test; not scenario-visible. |
| F9 | Order-service 502 detail echoes the dependency URL, which contains the user ID. | Unit test; not scenario-visible. |

Found by running the twin in slice 6.3 (not in the original review):

| # | Finding | How the twin shows it |
| --- | --- | --- |
| F10 | A 10 s failure burst keeps `order-service:dependency_failures` open for about 140 s. The rule uses `increase()` over a 2 m window, so the 20 s debounce never filters a short burst. This answers the open question in `transient_blip`. | `transient_blip` expects no anomaly (known failure). |
| F11 | After a fault clears, dependency evidence ages out of the window before the anomalies resolve, so the analyzer drifts to `order-service local behavior` (low) and then `insufficient evidence` for an incident that payment caused. | `diagnosis_drift_during_recovery` (known failure). |

| F12 | For about 20 s at onset the analyzer reports `order-service local behavior` (low) while payment is already failing: its 2 m failure ratio is still under 50% because healthy pre-fault traffic dilutes it. Found while fixing F11. | `onset_misattribution` (known failure, recorded exception). |

## 3. Design principles

- **Reuse, don't re-implement.** The twin runs the real `make_diagnosis`, the
  detector's state machine, and the controller's policy gates. A twin that
  re-implements the rules only tests itself.
- **Deterministic.** Fixed tick, no wall clock, no network, no unseeded
  randomness. The same scenario file always produces byte-identical output.
- **Cannot reach live systems.** No HTTP client, no Docker, no Prometheus
  connection from the simulator. Enforced by test (section 9).
- **Clearly simulated.** Every output carries `"simulated": true` and a banner.
  Nothing from the simulator is exported to the live Prometheus.
- **Abstention is a valid, expected outcome.** A scenario can require "no
  action" and that counts as a pass.
- **No new runtime dependencies.** Scenarios use TOML (`tomllib`, stdlib in
  Python 3.12). Test dependencies go in a new `requirements-dev.txt`, pinned.

## 4. Architecture

```text
 scenario.toml ──► World model ──► Metric store ──► Signal adapters
 (topology +        (per-tick        (counters,       (what Prometheus
  fault timeline)    facts)           windowed math)    would return)
                                                           │
                    ┌──────────────────────────────────────┘
                    ▼
        real Detector logic ─► real Analyzer logic ─► real Controller policy
                                                           │
                              Sim action adapter ◄─────────┘
                              (applies "clear failure" to the World)
                                                           │
                              Recorder ─► Report (timeline, metrics, diff vs baseline)
```

Virtual time advances in 1-second ticks. Components are evaluated on their own
real intervals (detector 10 s, analyzer 10 s, controller 15 s, scrape 5 s), so
interaction delays match the live stack.

## 5. Required seams (slice 6.0, no behaviour change)

The Phase 3-5 code reads the wall clock and module-level environment constants,
and mixes Prometheus I/O with decision logic. The twin needs four small seams.
All existing tests must still pass unchanged.

1. **Injectable clock.** Replace direct `datetime.now()` / `asyncio.sleep()` use
   with a small `Clock` object (`now()`, `async sleep(s)`). Production uses the
   real clock; the twin uses a virtual clock whose `sleep` advances simulated
   time and returns immediately. This is needed for the debounce/recovery
   windows and for the controller's verification loop.
2. **Signals separated from decisions.**
   - Detector: split `evaluate()` into `collect_signals()` (PromQL) and a pure
     `compute_checks(signals, config)`.
   - Analyzer: `collect_signals()` already exists; make `make_diagnosis` take
     the clock for its `observed_at` stamps.
   - Controller: `read_diagnoses`, `query_prometheus`, and `call_action` are
     already patchable I/O methods and stay as the seam.
3. **Config objects instead of import-time globals.** Introduce small frozen
   dataclasses (`DetectorConfig`, `AnalyzerConfig`, `ControllerConfig`) loaded
   from the environment by default, so one process can run the same scenario
   under several threshold sets. This also addresses F5.
4. **Dev dependencies.** Add `requirements-dev.txt` (pytest, pytest-asyncio) and
   set `asyncio_mode` / `asyncio_default_fixture_loop_scope` in `pytest.ini`.

**Known limitation of this approach:** the twin never executes the PromQL
strings, so it cannot catch a wrong query. PromQL correctness is still verified
by the live Compose demo (see decision D1 for the alternative).

## 6. World model

A versioned topology file (`simulator/topologies/self_healing_demo.v1.toml`)
describes services, dependency edges, call order, and baseline behaviour.

| Element | Modelled behaviour |
| --- | --- |
| Services | `user`, `order`, `payment`: availability, injected failure mode (`unavailable` 503, `error` 500, `slow` with delay), `target_down` (container stopped). |
| Dependency edges | `order -> user` then `order -> payment`, **sequential**: if the user call fails, payment is never called. |
| Traffic | Constant requests per second to `/orders`, with optional ramps and zero-traffic periods. |
| Latency | Baseline per service plus injected delay; the order service's 5 s client timeout turns long delays into `timeout` outcomes. |
| Telemetry | Per-tick request totals, 5xx counts, latency, dependency outcomes, business events. Injected failures return before routing, so they still count as 5xx. |
| `up` | `1` for injected failures (matches `/metrics` being exempt); `0` only for `target_down`. This is deliberate fidelity to the live system and is what exposes F3/F4. |
| Monitoring faults | Prometheus unreachable, detector down, analyzer down. |

**Metric store:** cumulative counters sampled at the scrape interval.
`increase(window)` is last-minus-first sample in the window. Real Prometheus
extrapolates to the window edges, so counts can differ slightly; scenarios
assert thresholds crossed and ordering of events, not exact counts, except
where the margin is large. p95 is taken from a latency distribution per tick
rather than reconstructing histogram buckets.

**Sim action adapter:** replaces the controller's `call_action`. It applies
"clear injected failure" to the World. Against a `target_down` service it
returns a connection failure, as the live call would. Approval is scripted in
the scenario (`approve_at`), standing in for the human.

## 7. Scenario format

```toml
name = "payment_injected_503"
topology = "self_healing_demo.v1"
duration_seconds = 600
traffic = { orders_per_second = 2 }

[[faults]]
at = 60
service = "payment"
mode = "unavailable"          # injected; target stays up

[[faults]]
at = 300
service = "payment"
mode = "clear"

[controller]
dry_run = false
allowed_confidence = ["high"]

[[approvals]]
at = 150
proposal = "first"

[expect]
anomalies_open = [{ id = "order-service:dependency_failures", within = 60 }]
leading_cause = { service = "order-service", cause = "payment-service is failing or degraded", confidence = "medium" }
proposals_created = 0
denials = ["confidence_medium_not_in_allowlist"]
```

An `[expect]` block is optional. Without it the scenario only records output.
Expectations support: anomaly opened/resolved within a time bound, leading
cause and confidence band, proposal count, denial reasons, action executed or
not, verification result, and "must not act".

## 8. Scenario catalogue

Expected values below were derived by reading the current code and must be
confirmed by running each scenario when it is authored. Any mismatch is a
finding to record, not something to silently adjust.

| Scenario | Fault | Expected outcome under current defaults |
| --- | --- | --- |
| `baseline_clean` | None | No anomalies, no diagnoses, no proposals. |
| `payment_injected_503` | Payment 503, `up=1` | Order and payment 5xx plus order dependency anomalies; `medium` cause "payment-service is failing or degraded"; denied by confidence allowlist (F4). |
| `payment_injected_500` | Payment 500 | Same as above with 500s. |
| `payment_target_down` | Payment container stopped, `up=0` | `critical` target anomaly; `high` "payment-service is unavailable"; proposal created; action call fails; result `failed`. |
| `user_injected_503` | User 503 | Order dependency anomaly; `medium` user-service cause; denied. |
| `slow_dependency` | Payment slow (3 s) | Latency anomalies; `medium` cause from dependency p95; denied. |
| `order_only_fault` | Order 503 | Order returns before calling dependencies, so dependency traffic dries up; expect `insufficient evidence` once the 2 m window empties, and no action. |
| `simultaneous_failures` | User and payment both fail | User call fails first and payment is never called, so only the user-service hypothesis has evidence. Confirms how sequential calls hide a second fault. |
| `no_traffic_with_fault` | Fault injected, zero requests | No request-based anomaly opens; the report marks this "undetectable", not "healthy". No action. |
| `transient_blip` | 10 s failure burst | Open question: the 2 m `increase()` window may keep the signal alive past the 20 s debounce. The scenario records the answer. |
| `prometheus_loss` | Prometheus unreachable | Detector unhealthy; existing anomalies not resolved; analyzer stale; controller unhealthy; no proposals. |
| `analyzer_loss` | Analyzer down | Controller unhealthy; no proposals. |
| `recovery_after_clear` | Fault, then cleared | Anomalies resolve after the window slides plus 30 s; verification result recorded. |
| `dry_run_incident` | Long fault, dry-run on | Exactly one `dry_run` proposal per incident (fails today, F1). |
| `pending_expires` | Proposal never approved | New proposal after expiry (fails today, F2). |
| `kill_switch_flip` | Kill switch enabled mid-incident | No execution after the flip (fails until config is runtime, F5). |
| `user_anomaly_wrong_attribution` | User latency anomaly while payment shows dependency failures | Diagnosis for `user-service` must not lead with a payment cause; no payment action proposed (fails today, F6). |
| `verification_timeout_reports_failed` | Action call succeeds but the postcondition never holds | Result is `failed`, further action is blocked beyond the cooldown (fails today, F7). |

## 9. Reports and comparison

Each run writes `simulator/out/<scenario>.json` and a Markdown summary:

- **Timeline:** fault time, anomaly open/resolve, diagnosis changes, proposal
  created/denied (with reason), approval, execution, verification, recovery.
- **Metrics:** detection delay, diagnosis delay, time to proposal, time to
  recovery, missed detections, false actions (any action in a `must not act`
  scenario), abstentions, and uncertainty (`insufficient_evidence` share).
- **Baseline comparison:** `python -m simulator compare --baseline baselines/v1`
  re-runs every scenario under the current code/config and prints only the
  differences. Baselines are checked-in JSON.
- **Config sweeps:** `--set detector.alert_for_seconds=10` runs the same
  scenarios under overridden thresholds so tuning is evidence-based.

Output is plain JSON and Markdown. A Grafana dashboard for simulation results
is deferred (decision D3).

## 10. Isolation guarantees

- `simulator/` is a top-level package, outside `services/`, so the Dockerfile's
  `COPY services` never ships it.
- It imports decision logic but never constructs an `httpx.AsyncClient`, never
  reads service URLs, and never calls an `/admin` or `/proposals` endpoint.
- **Test:** run every scenario with `socket.socket.connect` and
  `httpx.AsyncClient.request` patched to raise; any attempt fails the test.
- **Test:** assert that all report files contain `"simulated": true`.
- The sim action adapter can only mutate the in-memory World.

## 11. Work slices

**Workflow (decision D7):** one branch and one pull request per slice, named
`phase6/<slice>` (for example `phase6/6.0-seams`). A slice is complete only when
`python3 -m pytest -q` is green locally and in CI, the PR is merged to `main`,
and a short note is appended under "Slice notes" below. Tick boxes only then.

- [x] **6.-1 Setup and F9 hotfix** (branch `phase6/6.-1-setup`)
  - [x] Python 3.12 virtual environment on the versions pinned in `requirements.txt`; document setup in the README.
  - [x] `requirements-dev.txt` (pytest, pytest-asyncio, pinned) and `pytest.ini` with `asyncio_mode` and `asyncio_default_fixture_loop_scope`.
  - [x] Minimal GitHub Actions workflow running the test suite on push and PR (decision D6).
  - [x] Commit `PHASE6_PLAN.md` and the updated `MASTER_ROADMAP.md` (done as the first commit before this branch).
  - [x] F9 fix: remove the dependency URL from the order-service 502 detail, with a unit test.
  - [x] Baseline: 20 existing tests green locally (3.12) and in CI.
- [x] **6.0 Seams** (branch `phase6/6.0-seams`)
  - [x] Characterization tests for current detector, analyzer and controller behaviour, written before any refactor.
  - [x] Injectable `Clock` (`now()`, `async sleep(s)`); production uses the real clock.
  - [x] Detector split into `collect_signals()` and pure `compute_checks(signals, config)`.
  - [x] Analyzer `make_diagnosis` takes the clock for `observed_at`.
  - [x] Frozen `DetectorConfig`, `AnalyzerConfig`, `ControllerConfig` loaded from the environment by default.
  - [x] All 20 existing tests pass unchanged.
- [x] **6.1 World model and metric store** (branch `phase6/6.1-world`)
  - [x] Versioned topology loader (`simulator/topologies/self_healing_demo.v1.toml`).
  - [x] 1-second tick engine with sequential `order -> user -> payment` calls.
  - [x] Cumulative counters sampled at the scrape interval; windowed `increase()` and p95.
  - [x] `up` semantics: 1 for injected failures, 0 only for `target_down`.
  - [x] Unit tests against hand-computed values.
- [x] **6.2 Harness** (branch `phase6/6.2-harness`)
  - [x] Real detector, analyzer and controller wired to the world through sim adapters on the virtual clock.
  - [x] Sim action adapter mutates only the in-memory world; scripted `approve_at` stands in for the human.
  - [x] `baseline_clean` runs end to end.
  - [x] `payment_injected_503` runs end to end.
- [x] **6.3 Scenarios and expectations** (branch `phase6/6.3-scenarios`)
  - [x] TOML scenario loader.
  - [x] `[expect]` engine (anomaly timing, leading cause and confidence, proposal count, denial reasons, action executed or not, verification result, must-not-act).
  - [x] All catalogue scenarios authored (section 8): the 18 planned plus `verification_masks_refailure` (F3) and `diagnosis_drift_during_recovery` (F11) = 20.
  - [x] Every mismatch with the expected column recorded as a finding, not adjusted away.
- [x] **6.4 Reports, baselines, isolation** (branch `phase6/6.4-reports`)
  - [x] JSON and Markdown reports with timeline and metrics, every output labelled `"simulated": true`.
  - [x] Checked-in baseline (`baselines/v1`) and `python -m simulator compare`.
  - [x] `--set` threshold sweeps.
  - [x] Determinism test: two runs byte-identical.
  - [x] Isolation test: `socket.socket.connect` and `httpx.AsyncClient.request` patched to raise across every scenario.
- [x] **6.5 Fix what the twin found** (branch per fix, `phase6/6.5-fN`)
  - [x] F1 dry-run proposal duplication and unbounded growth.
  - [x] F2 pending proposals never expire.
  - [x] F3 verification passes on first poll (needs an application-level postcondition).
  - [x] F4 confidence mismatch (decide: change analyzer, allowlist, or demo; record the decision).
  - [x] F5 runtime-changeable kill switch.
  - [x] F6 cross-service attribution.
  - [x] F7 verification failure reported as `failed`.
  - [x] F8 retain the execution task.
  - [x] F10 transient burst outlives the debounce (design decision: shorter windows or a rate-based rule).
  - [x] F11 analyzer drifts to the wrong service while anomalies drain.
  - [x] Baseline updated deliberately after each fix; roadmap and README updated.
- [ ] **6.6 (optional) Calibration** (branch `phase6/6.6-calibration`)
  - [ ] Record real Prometheus values from one live Compose run of `payment_injected_503`.
  - [ ] Twin counts fall within a stated tolerance, or the gap is documented.

### Slice notes

_Appended as slices complete._

- **6.0:** Characterization goldens (18 cases in `tests/golden/`) were committed before the refactor and pass unchanged after it, as do all 21 earlier tests. Added `services/shared/clock.py` (`Clock`, `SystemClock`), `DetectorConfig`/`AnalyzerConfig`/`ControllerConfig` with a `from_globals()` loader, detector `collect_signals()` + pure `compute_checks()`, and optional `config`/`clock` constructor arguments on all three components. With no arguments each component still reads the module-level environment settings at call time, so existing tests and production behaviour are unchanged. Config dataclass defaults equal the docker-compose values, so the simulator gets deterministic settings without reading the environment. Caveat: the Prometheus gauges and counters are process-global, so simulator runs share them (they are never exported). Caveat: the controller still calls module `KILL_SWITCH`/`DRY_RUN` via `from_globals()`; making the switch runtime-changeable is F5 in slice 6.5.

- **6.-1:** Python 3.12 venv on pinned versions; 20 existing tests green, plus one new F9 test (21 total). F9 fixed: the order-service 502 detail now reads `User service unavailable` / `Payment service unavailable` instead of echoing the dependency URL.
- **6.1:** Added `simulator/` (outside `services/`, so never shipped in the image): `topology.py` + `topologies/self_healing_demo.v1.toml`, `metrics.py` (`MetricStore`: counters sampled at 5 s scrapes, `increase_by` = last-minus-first sample in window, weighted-quantile `p95_by` over raw observations), and `world.py` (1 s tick engine, sequential order->user->payment calls, faults `unavailable`/`error`/`slow`/`target_down`, monitoring faults, `admin_clear_failure`). 16 unit tests assert hand-computed counts (60 tests total). Modelling assumptions recorded in `world.py`: a callee records no sample when the caller times out; counters are pre-existing at 0 (live series appear on first use); `increase` has no edge extrapolation; p95 uses raw observations, not histogram buckets.
- **6.2:** Added `simulator/clock.py` (`VirtualClock`: `sleep` parks the caller until the engine reaches the wake time), `simulator/scenario.py` (dataclasses; the TOML loader is slice 6.3) and `simulator/harness.py`, which runs the REAL `Detector`, `Analyzer` and `Controller` and replaces only I/O: `collect_signals`/`read_anomalies`/`read_diagnoses`/`query_prometheus`/`call_action` are rebound on the instances to read the in-memory store or mutate the in-memory world. The action adapter refuses anything except `/admin/failure {"enabled": false}`. One more production seam: `Controller(id_factory=...)`, needed so proposal and audit IDs are deterministic. Evaluation offsets are fixed (detector 0, analyzer 3, controller 7 within each cycle). The harness records a timeline (faults, anomalies, diagnoses, policy decisions, proposals, approvals, actions, component health). Run twice, identical output. 65 tests. **Findings so far, to be asserted in 6.3:** with payment returning 503 the analyzer first says `insufficient evidence`, then `order-service local behavior` (low) for about 20 s, and only then `payment-service is failing or degraded` (medium); after the fault clears and while anomalies linger it flips back to `order-service local behavior`; and `payment_target_down` yields a proposal that fails because the target is unreachable, then a long cooldown. `PromQL` strings are not executed (limitation recorded in section 5).
- **6.3:** Added `simulator/loader.py` (TOML loader, unknown keys rejected), `simulator/expect.py` (anomaly open/resolve timing, leading cause and confidence, never-leading, proposal counts, denial reasons incl. wildcards, action executed, verification result, must-not-act, final component health, undetected fault) and `simulator/runner.py`, plus 20 scenarios in `simulator/scenarios/`. Outcome per scenario is `pass`, `fail`, `known_failure` or `unexpected_pass`; the test suite accepts only `pass` and `known_failure`, so fixing a defect forces the marker to be removed. **Results, 20 scenarios:** 12 pass and 8 are known failures. **Six known failures confirm the review:** F1 (`dry_run_incident` created 68 proposals in 600 s), F2 (`pending_expires` created 1), F3 (`verification_masks_refailure` reports succeeded), F5 (`kill_switch_flip` still executes), F6 (`user_anomaly_wrong_attribution`: a lingering user-service anomaly was led by "payment-service is unavailable"), F7 (`verification_timeout_reports_failed` reports unknown). **Two new findings, not in the original review:** F10 and F11 above. **Plan expectations that held:** the F4 gap (`payment_injected_503/500`, `user_injected_503`, `slow_dependency` are all medium and denied), sequential calls hiding a second fault (`simultaneous_failures`), no-traffic faults are undetectable and cause no action, monitoring loss makes all three components unhealthy without resolving anomalies, analyzer loss blocks proposals, and `order_only_fault` ends in `insufficient evidence` once the window empties. `kill_switch_flip` uses a `[[controller_changes]]` step that needs `Controller.set_kill_switch`, which does not exist until F5 is fixed (the harness records `runtime_change_unsupported`). F4 is documented as an expected denial rather than marked a failure; deciding whether to change the analyzer, the allowlist or the demo is slice 6.5.
- **6.4:** Added `simulator/report.py` (metrics, full JSON report, compact summary, Markdown, baseline diff) and `python -m simulator {list,run,baseline,compare}` with `--set section.key=value` sweeps. Metrics: detection, diagnosis, proposal and recovery delay, missed detections, false actions (any action in a `must_not_act` scenario), abstentions, insufficient-evidence share, and an `assessment` that keeps `undetectable` distinct from `healthy`. `simulator/baselines/v1/` holds one checked-in summary per scenario; a test fails if current behaviour drifts from it, so every behavioural change must update the baseline deliberately. Determinism is tested in-process and across processes with different `PYTHONHASHSEED`. Isolation is tested three ways: the `simulator` package imports no network or process modules (AST check), every scenario runs with `socket.connect`, `httpx.AsyncClient.request/send/get/post` patched to raise, and the action adapter rejects anything but the allowlisted `/admin/failure {"enabled": false}`. The simulator is excluded via `.dockerignore` and never copied by the Dockerfile. Output goes to the git-ignored `simulator/out/`.

- **6.5 (in progress):** **F11:** The same recent-window gate makes anomalies resolve about 60 s after a fix instead of 150 s (`time_to_recovery_seconds` 150 -> 60 in six scenarios), which removed the post-fix drift to `order-service local behavior`; `diagnosis_drift_during_recovery` now passes when checked after the clear (a new `after` option on `never_leading`). Checking it exposed a different defect at fault onset, recorded as F12 with scenario `onset_misattribution` (21 scenarios now). **F10:** The detector's error-rate, latency and dependency rules now also require the signal in a short recent window (`RECENT_WINDOW`, default 15 s) in addition to the 2 m window; `target_unavailable` is not gated. I swept `recent_window` (10, 15, 20, 30 s) with the twin before choosing: 10 s and 15 s both filter the 10 s burst while every sustained scenario keeps its 20 s detection delay; 20 s and 30 s do not filter it, because the recent window outlasts the 20 s debounce. 15 s covers three 5 s scrapes, so it is sturdier than 10 s. `transient_blip` flipped to pass. The detector now issues three more queries; the original detector test and the characterization fakes were extended deliberately and only explanation text and the query list changed in the goldens. **F4:** Resolved as decision D8: the README demo and a docker-compose comment were wrong, the code was not. Neither the analyzer's confidence nor the `high` allowlist default changed. The README now explains why an injected failure produces no proposal by default and gives two working paths (stop the container for a high-confidence diagnosis, or allow `high,medium` for the injected-failure demo). Twin evidence unchanged: `payment_injected_503/500` and `user_injected_503` still assert the `confidence_medium_not_in_allowlist` denial. A stopped container cannot accept the clear call, so Option A's action fails by design. **F8:** Added `Controller.spawn()`, which keeps a strong reference to each background task until it finishes, logs a failure instead of swallowing it, and cancels outstanding tasks in `close()`. The approve endpoint uses it. No scenario or golden changed (the harness already retained its own tasks). **F3:** The postcondition is now application-level: the target's own 5xx ratio over a 30 s window must be 0 (`or vector(0)` handles a service that never had a 5xx; 0/0 with no traffic is NaN and treated as no observation), read together with a separate `up` liveness query so a target that is down is an observed failure instead of missing data. The twin evaluates the controller's exact query text. `verification_masks_refailure` flipped to pass (`succeeded` -> `failed`, at t=210). Genuine recovery still verifies, but later: `recovery_after_clear` succeeds at t=225 instead of 205 because the old check passed before the failures had aged out. Test changes made deliberately: the Phase 5 success test and the characterization fakes now answer `up` and the ratio separately, the lifecycle goldens carry the new evidence fields, and the evidence shape gained `liveness_query` and `observed_liveness`. Not covered by the twin: the PromQL text itself (limitation in section 5), so validate it once against live Prometheus. **F7:** Verification now reports `succeeded` when the postcondition held, `failed` when it was observed not to hold at any poll and never held, and `unknown` only when it could not be observed at all. `verification_timeout_reports_failed` flipped to pass and lost its marker. Deliberate test changes: a new `controller_lifecycle_verification_failed` golden, the `unknown` golden now models an unobservable query, and the seam test is parametrised for both outcomes; the original Phase 5 timeout test is unchanged (zero window, nothing observed, still `unknown`). Still open from the roadmap acceptance list: a failed verification does not block further action beyond the cooldown. **F6:** `make_diagnosis` now builds hypotheses only for dependencies in scope: the order service considers both, a leaf service only itself (its own target health and how the order service saw calls to it). `user_anomaly_wrong_attribution` flipped to pass: the lingering user-service diagnosis went from 'payment-service is unavailable' (high) to 'insufficient evidence', so no cross-service action can be proposed from it. Existing analyzer goldens did not cover this case and were unchanged; only that scenario changed in the baseline. **F5:** Added `Controller.set_kill_switch()`, a runtime override layered over the configured value, plus `GET/POST /kill-switch`. It blocks new proposals, rejects approval (`kill_switch_active`) and denies execution of an already-approved proposal; each change is audited as `kill_switch_changed`. `kill_switch_flip` passes and lost its marker; only that scenario changed in the baseline. The endpoint is unauthenticated (Phase 8) and can also release the switch, which is a deliberate demo trade-off recorded here. **F2:** The expiry sweep now covers `pending` as well as `approved` proposals, reusing the evaluation timestamp so no extra clock reads were added (lifecycle goldens unchanged). An unapproved proposal becomes `expired` after `approval_expiry_seconds` and the action is unblocked, so `pending_expires` went from 1 proposal to 5 and lost its known-failure marker. Baseline side effect, accepted: in `user_anomaly_wrong_attribution` the genuine payment incident now re-proposes after each expiry (1 -> 3 proposals). Open design question for later: an unattended incident re-proposes every expiry window; memory is bounded by F1's retention, but a limit on re-proposals may be wanted. **F1:** Gate 6 now treats `dry_run` as an active status, a dry-run proposal is closed as `dry_run_resolved` once its diagnosis has been absent for two evaluation intervals (so a second incident gets a second proposal), and finished proposals beyond `PROPOSAL_RETENTION` (200) are pruned. `dry_run_incident` went from 68 proposals to 1 and its known-failure marker was removed; only that scenario changed in the baseline.

## 12. Decisions (confirmed 2026-12-15)

| ID | Question | Decision |
| --- | --- | --- |
| D1 | Seam at decision logic or at `query()`? | Extract pure functions. |
| D2 | Fix Phase 5 findings before or after the twin? | After, in slice 6.5, each driven by a failing scenario. F9 is fixed early in 6.-1. |
| D3 | Simulation dashboard in Grafana? | Deferred. Reports first. |
| D4 | Tick size? | 1 second. |
| D5 | Scenario format? | TOML. |
| D6 | CI now or in Phase 8? | A minimal test-only GitHub Actions workflow now (6.-1). Linting, scanning and image builds stay in Phase 8. |
| D7 | Branching? | One branch and PR per slice; `main` stays green. |
| D8 | F4: change the analyzer, the allowlist default, or the demo? | Change the demo and docs only (decided during slice 6.5; the owner can overrule). Injected failures are genuinely medium-confidence evidence because the target is still up, and the safe default `high` stays. The README now documents both ways to see a proposal. |

## 13. Acceptance criteria

Tick only when verified, not when planned.

- [x] Scenarios are repeatable: two runs with the same input produce identical output.
- [x] The simulator cannot call live service, admin, Prometheus, or recovery endpoints (isolation tests pass).
- [x] High-risk or ambiguous scenarios (`insufficient_evidence`, monitoring loss, simultaneous failures, no traffic) never execute an action.
- [x] A scenario lacking evidence ends in "unknown / no action", never "healthy".
- [x] Changing a threshold or policy can be compared against the baseline scenario set with a readable diff.
- [x] The report states detection/recovery times, false actions, missed detections, and uncertainty.
- [x] All simulated output is labelled simulated.
- [x] Phases 1-5 behaviour is unchanged by slice 6.0 (existing tests green, characterization tests added).
- [ ] F1-F12 are each fixed or have a recorded, accepted exception (F12 is a recorded exception pending an owner decision).

## 14. Out of scope

- A full Docker or production-traffic replica.
- A self-modifying or learning twin.
- Any live call from the simulator, or writing simulated metrics to live Prometheus.
- ML models or threshold auto-tuning (Phase 7, and only after evaluation sets exist).
- Authentication, persistence, durable audit storage (Phases 7-8).

## 15. Risks

- **Fidelity drift.** The twin can diverge from real Prometheus semantics
  (extrapolation, scrape jitter). Mitigated by asserting thresholds and order,
  not exact counts, and by optional calibration (6.6).
- **Async plus virtual time.** The controller's verify loop uses `asyncio.sleep`.
  Mitigated by running everything on one event loop with a sim `sleep` that
  advances the engine and returns at once.
- **Refactor risk in slice 6.0.** Mitigated by characterization tests written
  before the refactor.
- **Twin-says-pass false confidence.** A passing twin does not prove the live
  PromQL is right. Keep the live Compose demo in the checklist.

## 16. Exit criteria for Phase 7

Phase 6 is ready to feed Phase 7 (incident history and evaluated intelligence)
when the scenario set is stable, every scenario has an expected outcome that
passes or has a recorded, understood exception, and a baseline exists. Those
scenarios then become the first fixed evaluation set for measuring any change
to diagnosis quality.
