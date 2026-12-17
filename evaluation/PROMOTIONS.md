# Rule promotions

Every change to a decision component's rules is recorded here (PHASE7_PLAN.md section 9). A promotion needs: a `RULES_VERSION` bump, the `python -m simulator compare` and `python -m evaluation compare` diffs, no regression in unsafe proposals, abstention quality or any per-service top-1, an improvement in the targeted metric, and a named human reviewer. Rollback means reverting the PR that bumped the version.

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
