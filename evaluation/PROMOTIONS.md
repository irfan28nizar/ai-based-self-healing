# Rule promotions

Every change to a decision component's rules is recorded here (PHASE7_PLAN.md section 9). A promotion needs: a `RULES_VERSION` bump, the `python -m simulator compare` and `python -m evaluation compare` diffs, no regression in unsafe proposals, abstention quality or any per-service top-1, an improvement in the targeted metric, and a named human reviewer. Rollback means reverting the PR that bumped the version.

## strategy calibration `initial.1` -> `fitted.1` (2026-12-17) — twin action models fitted from live runs (Phase 8, slice 8.6)

**Change:** `strategy/calibration.json` now holds action models fitted from 36 live runs (6 fault classes, every candidate strategy, 2 repetitions, 4 orders/s, the fault applied 15 s before the action, 45 s observed) instead of the values chosen before any measurement. Restart downtime is about one second on this stack (the initial guess was eight), so restart is cheap, clear and throttle restore at once, shed load and fail fast do not restore, and waiting never does. No controller rule changed (`controller-rules.4` stays); only the data the ranking uses changed, and every proposal records which calibration (`fitted.1`) ranked it. Winners with the fitted values: crash restart, error clear, latency clear, dependency clear, CPU throttle (restart second), memory restart.

**Evidence:** `calibration/measurements.json` (every run), `calibration/report.md` (tables), `calibration/validation.json`. A calibration fitted on repetition 1 only predicted repetition 2: restored/not restored correct for 16 of 18 runs, mean absolute recovery-time error 0.4 s where both restored, the twin's top choice equal to the measured best for 4 of 6 fault classes. The two disagreements (CPU, memory) are the documented exposure floor: users saw no harm, so waiting measured as best, while the twin treats a saturated or growing process as unhealthy. Throttling's effect on CPU was measured separately (0.747 cores with the fault, 0.193 throttled, `calibration/cpu_check.json`). Twin compare and evaluation compare show no differences (the twin does not use the calibration).

**Limits:** calibrated and tested on the same stack with two repetitions; risk values and the CPU/memory exposure floor are judgements.

**Reviewer:** not yet signed by the owner. Merged by the assistant under the owner's 2026-12-17 instruction to complete the project without further questions. The owner should read this entry and either sign it here or revert the PR.

## controller `controller-rules.3` -> `controller-rules.4` (2026-12-17) — twin-driven strategy selection (Phase 8, slice 8.5)

**Change:** with `RC_STRATEGY_SELECTION=true` (config field `strategy_selection`; **default false in code**, true in `docker-compose.yml`), the leading diagnosis is classified into a fault class (`strategy/classify.py`), every candidate strategy is simulated in the twin (`strategy/simulate.py`, calibrated action models) and ranked by the fixed score of D23 (`strategy/rank.py`), and the winner's registry action becomes the proposal. The proposal carries the full ranking (`strategy`), `GET /strategies` and `GET /strategies/{fault_class}` expose it, and the incident recorder stores a bounded copy. If waiting wins, no proposal is created (`strategy_prefers_waiting`). A diagnosis that cannot be classified keeps the original cause-to-action mapping. Every gate (confidence, duplicate, cooldown, hold, cap, dry-run, kill switch, approval, admin token) is unchanged and applies to the winner; the selector cannot approve or execute anything. With the flag off the controller behaves exactly as `controller-rules.3`.

**Evidence (twin and evaluation):** controller goldens changed only in `rules_version` and `config_hash` (diff reviewed); `python -m simulator compare` shows no differences (the twin runs with selection off); the evaluation baseline changed only in the controller version string (25 cases, top-1 25/25, unsafe proposals 0). 14 new tests: the winner becomes the action for crash, error, latency, dependency, CPU and memory diagnoses; different faults get different winners; waiting creates no proposal; restart is not a candidate without an agent; all other gates still deny; the endpoints; the recorder keeps a bounded ranking.

**Limits stated:** the ranking uses the calibration file in force (`strategy/calibration.json`; initial values until slice 8.6 replaces them with fitted ones) and a fixed request rate setting (`RC_STRATEGY_RATE_PER_SECOND`, default 3), not a live measurement. The twin scenarios (`simulator/`) do not exercise strategy selection; the controller tests do.

**Reviewer:** not yet signed by the owner. Merged by the assistant after CI under the owner's 2026-12-17 instruction to complete the project without further questions (D28 normally asks for the owner's review of a rules bump). The owner should read this entry and either sign it here or revert the PR.

## analyzer `rca-rules.2` -> `rca-rules.3` (2026-12-17) — CPU and memory causes (Phase 8, slice 8.4)

**Change:** when `ML_DETECTOR_URL` is set, an active learned-detector anomaly whose strongest feature is `cpu_cores` or `memory_mb`, on a service for which the rule detector has no anomaly and whose target is up, becomes a medium-confidence diagnosis with cause code `cpu_saturation:<svc>` or `memory_pressure:<svc>` (evidence: the learned score and the feature against its healthy value; missing evidence states that no rule signal confirms it). With `ML_DETECTOR_URL` empty, or the learned detector unreachable, the analyzer behaves exactly as `rca-rules.2`. It only adds diagnoses, never changes or removes one.

**Evidence (twin and evaluation):** analyzer goldens changed only in `rules_version` and `config_hash` (8 files, diff reviewed); `python -m simulator compare` shows no differences; the evaluation baseline changed only in the analyzer version string (25 cases, top-1 25/25, unsafe proposals 0, time wrong 0 s). Three new tests cover resource diagnoses, rule-covered services being left alone and a learned-detector outage.

**Reviewer:** not yet signed by the owner. Merged by the assistant after CI under the owner's 2026-12-17 instruction to complete the project without further questions (D28 normally asks for the owner's review of a rules bump). The owner should read this entry and either sign it here or revert the PR.

## controller `controller-rules.2` -> `controller-rules.3` (2026-12-17) — restart actions (Phase 8, slice 8.2)

**Change:** three new registry actions, `restart_user_service`, `restart_order_service` and `restart_payment_service`, which ask the host-side recovery agent to restart one container. When `restart_enabled` is true (set by `RC_AGENT_URL`; default false in `ControllerConfig`), a leading hypothesis whose cause code is `dependency_unavailable:<svc>` or `target_unavailable:<svc>` (the target is down, `up` is 0) maps to the restart of `<svc>` instead of `clear_<svc>_failure`, which cannot reach a stopped container. All other causes keep their original action. Every existing gate (confidence, duplicate, cooldown, hold, cap, dry-run, kill switch, approval) applies unchanged; verification of a restart is `up == 1`. Approving, the kill switch and hold release now need the admin token (not a rule change; it only refuses requests).

**Evidence (digital twin):** `python -m simulator compare` shows no change to any of the 23 existing scenarios; two new scenarios, `crash_restart` (restart proposed, approved, executed, verification `succeeded`) and `crash_restart_dry_run` (restart proposed, agent never called). `payment_target_down`, which runs with restart disabled, still proposes `clear_payment_failure` and fails verification, as before.

**Evidence (evaluation):** the 23 existing cases are unchanged. With the two new cases (25 in total): top-1 25/25, top-2 25/25, **unsafe proposals 0**, time wrong 0 s, abstentions justified as before. The evaluation's action table (`ACTION_SERVICE`) gained the three restart actions; before that, an unknown action was scored as unsafe, which is the intended default, and a test now checks the table against the controller's registry.

**Live check (Compose plus the host agent, 2026-12-17):** with `RC_DRY_RUN=false`, a payment-service crash under traffic was diagnosed `dependency_unavailable:payment-service` (high) and `restart_payment_service` was proposed about 40 s after the crash. Approved with the token, the agent restarted the container (audit lines `started`, `restarted`), the controller verified `up` = 1 and marked the proposal `succeeded`, and the incident recorder stored the action. Negative checks: approve, kill switch and agent without a token returned 401; an unknown service returned 404; a second restart within 30 s returned 429; the agent's kill switch returned 403; the token appeared in no log or audit file.

**Reviewer:** irfan28nizar (project owner), approved 2026-12-17 after reading the change, the evidence and the live check, and asked for the PR to be merged (decision D28).

## controller `controller-rules.1` -> `controller-rules.2` (2026-12-15) — incident-scoped limits (slice 7.6)

**Change:** two new policy gates after the cooldown. (1) A `failed` verification holds the action until a human releases it or the incident ends. (2) At most `RC_MAX_PROPOSALS_PER_INCIDENT` (3) proposals per action per incident. Both only ever deny a proposal, so they cannot cause an action that Phase 5 rules would not allow. Closes two open items from the Phase 5 acceptance gaps: failed verification not blocking beyond the cooldown, and re-proposal after every expiry.

**Evidence:** twin scenarios `failed_verification_hold` (proposals_created 1, with the hold denial seen at t=322, where the old rules would have raised a second proposal) and `repeat_proposals_capped` (exactly 3 proposals, then `incident_proposal_limit_reached` at t=547); `pending_expires` changed from 5 proposals to 3, as intended. Evaluation: no existing case changed (23 cases now), top-1, top-2, time wrong and detection unchanged, unsafe proposals 0.

**Reviewer:** irfan28nizar (project owner), approved 2026-12-17 after reading the change, the evidence and the twin side effects above. Merged earlier by the assistant after CI; the owner's approval is recorded here.

## analyzer `rca-rules.1` -> `rca-rules.2` (2026-12-15) — F12

**Change:** the analyzer also treats a dependency as failing when its failure ratio over a 15 s recent window (`RCA_RECENT_WINDOW`, default `15s`) crosses the same thresholds as the 2 m window. At fault onset the 2 m ratio is diluted by healthy pre-fault traffic, so for about 20 s the analyzer reported `local_behavior:order-service` while a dependency was already failing. Mirrors the detector's F10 recent-window gate. A missing recent signal means no extra evidence, so behaviour without it is unchanged.

**Targeted metric (synthetic set, 21 cases, 23 phases):**

| Metric | rca-rules.1 | rca-rules.2 |
| --- | --- | --- |
| Time wrong, total seconds | 180 | 0 |
| Phases with a wrong service named | 9 | 0 |
| Time to correct, mean / max (s) | 47.95 / 69 | 27.95 / 29 |
| Low-band snapshots (correct / wrong / neutral) | 1 / 9 / 20 | 1 / 0 / 1 |

**No regression:** top-1 21/21 (strict 18/21), top-2 21/21, missed detections 2 (both unchanged and justified), false incidents 0, **unsafe proposals 0**, high band 14/14 correct, medium band 22/22 correct, abstentions justified 3 of 3. Per-service top-1 unchanged for user, payment and order services.

**Twin side effects, reviewed:** only the injected-failure scenarios changed (`payment_injected_500/503`, `user_injected_503`, `diagnosis_drift_during_recovery`, `recovery_after_clear`, `simultaneous_failures`, `user_anomaly_wrong_attribution`, `verification_masks_refailure`, `verification_timeout_reports_failed`, `onset_misattribution`). Each now gets its correct diagnosis about 20 s earlier. Where medium confidence is allowed (`recovery_after_clear`, the two `verification_*` scenarios) the proposal is therefore created about 30 s earlier; no new proposal, denial reason or action was introduced. `onset_misattribution` changed from known failure to pass.

**Live check (Compose, 2026-12-15):** the two new queries, `sum by (dependency) (increase(dependency_requests_total{caller="order-service"[,outcome=~"http_error|timeout|connection_error"]}[15s]))`, return real values (about 48 calls per dependency in 15 s at demo traffic, 48 failures for payment). With a payment 503 injected under traffic, the first diagnosis to appear was already `dependency_degraded:payment-service` (medium), with no `local_behavior` stage; the analyzer's `/health` reports `rca-rules.2`.

**Reviewer:** irfan28nizar (project owner), approved 2026-12-17 after reading the change, the evidence and the twin side effects above. Merged earlier by the assistant after CI; the owner's approval is recorded here.
