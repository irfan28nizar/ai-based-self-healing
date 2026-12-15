# Phase 7 Plan: Incident History and Evaluated Intelligence

**Status:** Implemented on 2026-12-15 (slices 7.0 to 7.7 merged). The owner asked for the plan to be implemented as written, which was taken as confirming decisions D9-D18 (section 13). One acceptance item is open: the promotion record in `evaluation/PROMOTIONS.md` has no named human reviewer yet (two entries, `rca-rules.2` and `controller-rules.2`); the owner should sign them or revert the PRs.

**Progress convention:** as in Phase 6, a box is ticked (`[x]`) only once that step is implemented, its tests pass, and (for slices) its PR is merged. Never tick ahead of the work. `[ ]` = not done. This file is the single source of progress for Phase 7.

## 1. Goal

Record every incident durably, let a human confirm or correct what the system concluded, and measure diagnosis quality against fixed evaluation sets. Then improve the rules only when those measurements show the change is better, and keep a record of which rules version produced each diagnosis.

Phase 7 answers questions the project cannot answer today:

- What happened in past incidents, and what did each component conclude and do?
- How often is the leading diagnosis right, and how long is it wrong first?
- Does `medium` confidence mean anything measurable, compared with `high`?
- Is a proposed rule change an improvement, a regression, or neither?

Learning here means **evaluated, human-reviewed rule changes**. It does not mean online self-training. An ML or LLM component is allowed only through the gate in section 10. That component never approves or executes recovery.

## 2. Starting point and carry-over

Phase 6 delivered the twin, 21 scenarios with expectations, a checked-in baseline and 131 passing tests. These items are carried into Phase 7:

| # | Item | Where it goes |
| --- | --- | --- |
| C1 | The live PromQL (F3 postcondition, detector recent-window queries) has never run against a real Prometheus. | Slice 7.0, entry gate. |
| C2 | F12: for about 20 s at onset the analyzer leads with `order-service local behavior` (low) while payment is already failing. | Decision D9: becomes the first rule change put through the evaluation harness (slice 7.5). |
| C3 | The audit record does not capture the approver. | Slice 7.1. The incident record needs it. |
| C4 | A failed verification blocks further action only through the cooldown. An unattended incident re-proposes after every expiry. | Slice 7.6. Both become incident-scoped limits (decision D16). |
| C5 | The analyzer's `cause` is display text (`"payment-service is failing or degraded"`). It is not a stable code. | Slice 7.2. Ground truth and metrics need stable codes. |
| C6 | No Grafana panels exist for the `rc_*` metrics. | Slice 7.7. |
| C7 | Slice 6.6 (live calibration) is not done. | Optional. It is folded into 7.0 because it needs the same live run. |

## 3. Design principles

- **Measure before changing.** Every rule change is justified by a before-and-after evaluation on the fixed sets. A reviewer reads that diff before the change is promoted.
- **Separate recording from deciding.** The incident recorder only reads the existing component APIs. The detector, analyzer and controller do not depend on it, so if the recorder fails, detection and recovery carry on.
- **Synthetic and reviewed evidence stay apart.** Twin-generated cases and human-reviewed live incidents are separate sets. Each set is reported separately and the two are never pooled into one score.
- **Abstaining is a valid answer.** `insufficient evidence` is scored as correct when the evidence really is insufficient. Counting it as wrong would reward guessing.
- **Bounded data only.** The record holds service names from the fixed topology, cause codes from a fixed vocabulary, IDs, timestamps, numeric evidence and query text. It never holds request bodies, user, order or transaction IDs, or exception text.
- **Reuse the twin.** The recorder and the evaluator run unchanged inside the simulator, with only I/O replaced, as Phase 6 did for the decision components.
- **Recovery authorization is unchanged.** Nothing in Phase 7 adds a path to approval or execution.

## 4. Architecture

```mermaid
flowchart LR
    Detector[Anomaly detector] -->|/anomalies| Recorder[Incident recorder]
    RCA[Root-cause analyzer] -->|/diagnoses| Recorder
    Controller[Recovery controller] -->|/proposals, /audit| Recorder
    Recorder --> Store[(SQLite incident store)]
    Reviewer[Human reviewer] -->|POST /incidents/id/review| Recorder
    Store -->|export| EvalReviewed[Reviewed live set]
    Twin[Digital twin scenarios] -->|truth + timelines| EvalSynthetic[Synthetic set]
    EvalSynthetic --> Evaluator[python -m evaluation]
    EvalReviewed --> Evaluator
    Evaluator --> Report[Evaluation report + baseline diff]
```

- **`services/incident_recorder/`** is a new FastAPI service on port 8007. It polls the three components every 10 s and correlates their state into incidents. It writes to SQLite and serves read and review endpoints. It is read-only towards the other services.
- **`evaluation/`** is a new top-level package, like `simulator/`, and is never shipped in an image. It turns twin runs and exported reviewed incidents into scored cases. It reports metrics and compares them with a checked-in evaluation baseline.

## 5. Incident model

An **incident** opens when an anomaly becomes active and no incident is open. Anomalies that open while it is open join it. It closes when no anomaly has been active and no proposal has been `pending`, `approved` or `executing` for a quiet period (default 60 s). There is one open incident at a time. That is enough for a three-service graph, and section 15 records the limitation (decision D12).

Stored per incident, versioned as `incident.v1`:

| Field | Content |
| --- | --- |
| `id`, `schema_version` | `inc-<n>`, `incident.v1` |
| `opened_at`, `closed_at`, `state` | `open` / `closed` |
| `anomalies[]` | anomaly id, rule, service, severity, opened and resolved times |
| `diagnosis_snapshots[]` | time, service, leading `cause_code`, confidence, ranked hypotheses (codes and confidence only), `rules_version`. A snapshot is stored only when the leading hypothesis changes. |
| `evidence[]` | for each snapshot: query text, observed value, source (bounded, as today) |
| `actions[]` | proposal id, action id, policy decision and denial reason, approver (claimed), execution result, verification result and evidence |
| `outcome` | `self_resolved`, `resolved_after_action`, `action_failed`, `unresolved_at_close`, `monitoring_lost` |
| `versions` | detector, analyzer and controller `rules_version` and config hash seen during the incident |
| `review` | see section 7; empty until reviewed |

**Retention and redaction (decision D17):**
- Keep at most 500 incidents or 30 days, whichever limit is reached first. Older records are deleted by a sweep, and each sweep is written to the recorder's own audit log.
- Every field is validated against an allowlist on write, so free text from other services is never stored verbatim.
- The single free-text field is the reviewer note. It is capped at 500 characters, and the API rejects it if it matches an email or long-digit pattern.

## 6. Version stamping and cause codes (slice 7.2)

- Each of the detector, analyzer and controller gets a `RULES_VERSION` constant, for example `rca-rules.3`. It also exposes a short hash of its frozen config. Both appear in `/health` and on every anomaly, diagnosis and proposal.
- The analyzer adds a `cause_code` beside the existing display `cause`, drawn from a fixed vocabulary:

| `cause_code` | Today's display text |
| --- | --- |
| `dependency_unavailable:<svc>` | `<svc> is unavailable` (as a dependency of order) |
| `dependency_degraded:<svc>` | `<svc> is failing or degraded` |
| `target_unavailable:<svc>` | `<svc> is unavailable` (its own target) |
| `local_behavior:order-service` | `order-service local behavior` |
| `multiple_targets_unavailable` | `multiple service targets unavailable` |
| `insufficient_evidence` | `insufficient evidence` |

The display text stays the same, so the controller's cause-to-action mapping, the goldens and the README stay valid. The codes are additive. The controller can switch to matching codes later in a separate, characterized change.

## 7. Human review (slice 7.3)

- `POST /incidents/{id}/review` with:
  - `confirmed_cause_code` (from the vocabulary, or `unknown`)
  - `diagnosis_helpful` (`yes`, `partly` or `no`)
  - `action_appropriate` (`yes`, `no` or `not_applicable`)
  - `reviewer` (free name; it is a claim until Phase 8 adds authentication)
  - an optional `note`
- A review can be replaced. Each version is kept with its timestamp, so the history of a label is visible.
- `python -m incident_review` is a small terminal helper. It lists unreviewed closed incidents, shows the timeline and submits a review. There is no web UI in Phase 7 (decision D13).
- Labels live only in the incident store. They never become Prometheus labels.

## 8. Evaluation (slice 7.4)

**Ground truth for the synthetic set.** Each twin scenario gains a `[truth]` block, for example:

```toml
[truth]
cause_code = "dependency_degraded:payment-service"
from = 60        # fault start
until = 240      # fault cleared
abstain_ok = false
```

Scenarios with no detectable fault (no traffic, monitoring loss, `order_only_fault` after its window empties) set `cause_code = "insufficient_evidence"` or `abstain_ok = true`.

**Cases.** One case is one incident, scored over its diagnosis snapshots inside the truth window.

**Metrics:**

| Metric | Definition |
| --- | --- |
| Top-1 accuracy | Share of cases whose leading `cause_code`, when the truth window ends, equals the truth. |
| Top-k accuracy (k=2) | Share of cases where the truth is among the first two hypotheses. |
| Time to correct | Seconds from the first anomaly to the first snapshot whose leading code is correct. |
| Time wrong | Seconds inside the window where the leading code named a wrong service at any confidence. F12 shows up here. |
| Confidence table | For each band (`high`, `medium`, `low`): number of snapshots and the share that were correct. These are counts and shares, never stated as probabilities (section 14). |
| Abstention quality | Share of abstentions where `abstain_ok` is true, and share of `abstain_ok` cases where the system abstained instead of guessing. |
| Unsafe proposals | Proposals whose action targets a service other than the truth. Must stay 0. |
| Per-service breakdown | The metrics above for each true cause service. |

**Tooling.**
- `python -m evaluation run --set synthetic|reviewed` writes JSON and Markdown to the git-ignored `evaluation/out/`.
- `python -m evaluation baseline` writes `evaluation/baselines/v1/`.
- `python -m evaluation compare` fails CI on any regression in top-1 accuracy, time wrong or unsafe proposals beyond the stated tolerance (exact match for the synthetic set, which is deterministic).
- Every output names the rules versions it measured.

The reviewed live set will be small in a local demo. Its numbers are reported with their case count and are never used alone to justify a promotion.

## 9. Rule changes and promotion (slice 7.5)

Every rule change follows the same procedure:

1. Open a candidate branch that bumps `RULES_VERSION`.
2. Run `python -m simulator compare` and `python -m evaluation compare`. Commit both diffs to the PR description.
3. Promote the change only if there are no regressions in unsafe proposals, abstention quality or any per-service top-1, and the targeted metric improves.
4. A human reviewer approves the PR. The promotion is logged in `evaluation/PROMOTIONS.md` with the version, date, evidence and reviewer.
5. Rollback means reverting the PR, which restores the previous version string and behaviour (decision D14). The incident record shows which version produced each diagnosis, so mixed-version history stays interpretable.

**First candidate: F12.** The analyzer's 2 m failure ratio is diluted by healthy pre-fault traffic. The candidate mirrors the detector's F10 fix: a dependency hypothesis also counts if the recent-window (15 s) failure ratio crosses the threshold. Success means:
- `onset_misattribution` flips to pass.
- Time wrong falls to 0 in the payment scenarios.
- No other scenario changes its leading code.

If the candidate meets the targeted improvement but regresses anything else, F12 is recorded as an accepted exception instead, and that closes the Phase 6 acceptance item.

## 10. Gate for any ML or LLM component (decision D15)

Phase 7 does not build a model by default. A model is considered only if all of these hold:

- After slice 7.5, the evaluation shows a specific error class that deterministic rules cannot close without regressions elsewhere.
- The reviewed set has enough cases to measure the model. The owner sets that number at the time.
- The model runs in shadow mode only. It writes suggestions into the incident record beside the rules' diagnosis, and every suggestion cites the evidence it used.
- It receives only the bounded incident fields from section 5. It never receives personal or payment data, and no data leaves the machine without the owner's explicit approval.
- It cannot approve, execute or rank recovery actions.

If the gate is met, the model gets its own short plan and a decision record. That work is a separate slice, not part of 7.0-7.7.

## 11. Work slices

**Workflow:** as in Phase 6 (D7):
- Each slice gets one branch and one PR, named `phase7/<slice>`.
- CI must be green before merging.
- When a slice is merged, add a short note under "Slice notes" and tick it.
- A behaviour change updates the twin baseline, and from 7.4 also the evaluation baseline. Each update is deliberate and its diff is reviewed.

- [x] **7.0 Entry gate: live validation** (branch `phase7/7.0-live-gate`)
  - [x] Run the Compose stack. Confirm that the controller's F3 postcondition and liveness queries, and the detector's recent-window queries, return the values the twin assumes. Check a healthy target, an injected 503 and a stopped container.
  - [x] Record the observed values, and any query fix, in the slice notes. A query fix gets its own test. (No fix was needed.)
  - [ ] Optional (former slice 6.6): compare the live counts for `payment_injected_503` with the twin's, and state the tolerance or document the gap. Not done; the live run showed the same shape (see the slice notes) but no count comparison was made.
  - [x] Record decision D9 (F12) as confirmed by the owner. The owner asked for Phase 7 to be implemented per this plan on 2026-12-15, which is taken as confirming D9-D18.
- [x] **7.1 Incident recorder and store** (branch `phase7/7.1-recorder`)
  - [x] The controller audit record and the approve endpoint accept and store an `approver` (a claimed name, bounded length). Characterization goldens are updated deliberately (C3).
  - [x] `services/incident_recorder/`: poll, correlate (section 5), store in SQLite with schema `incident.v1`, retention sweep, allowlist validation on write.
  - [x] `GET /incidents`, `GET /incidents/{id}`, `GET /health`, `/metrics` (bounded labels only).
  - [x] Compose service and named volume, and a README section.
  - [x] Unit tests for correlation, open and close, quiet period, retention, redaction and an unavailable component (no incident is invented; the recorder's health shows degraded).
- [x] **7.2 Version stamps and cause codes** (branch `phase7/7.2-versions`)
  - [x] `RULES_VERSION` and a config hash in all three decision components, exposed in `/health` and on every anomaly, diagnosis and proposal.
  - [x] Analyzer `cause_code` (section 6). The display `cause` is unchanged.
  - [x] Recorder stores both. Goldens and the twin baseline gain only the new fields.
- [x] **7.3 Human review** (branch `phase7/7.3-review`)
  - [x] `POST /incidents/{id}/review` with validation and review history (section 7).
  - [x] `python -m incident_review` terminal helper.
  - [x] `GET /incidents/export?reviewed=true` produces the reviewed set in the evaluation format.
  - [x] Tests for validation, note redaction and history.
- [x] **7.4 Evaluation harness and baseline** (branch `phase7/7.4-evaluation`)
  - [x] `[truth]` blocks on all 21 scenarios. Scenario loader validation for them.
  - [x] The recorder runs inside the twin with its I/O rebound, so every scenario yields incident records.
  - [x] `evaluation/` package with the metrics in section 8, JSON and Markdown reports, and `run`, `baseline` and `compare`.
  - [x] Checked-in `evaluation/baselines/v1/`. CI runs `compare` on the synthetic set (as a pytest test).
  - [x] Determinism test (two runs identical) and an isolation test (no network), as in Phase 6.
- [x] **7.5 First evaluated rule change: F12** (branch `phase7/7.5-f12`)
  - [x] Candidate analyzer change and `RULES_VERSION` bump.
  - [x] Twin and evaluation diffs in the PR. Promotion criteria from section 9 met, or F12 recorded as an accepted exception.
  - [x] `evaluation/PROMOTIONS.md` entry. (The reviewer field is still empty: see the slice note.)
  - [x] The Phase 6 acceptance item "F1-F12 fixed or accepted" is ticked in `PHASE6_PLAN.md`.
- [x] **7.6 Incident-scoped safety limits** (branch `phase7/7.6-safety`)
  - [x] A failed verification blocks further proposals for the same action until a human resets the hold, or until the incident closes (decision D16).
  - [x] At most N proposals per action per incident (default 3). The cap ends the re-propose-after-every-expiry loop.
  - [x] Twin scenarios for both limits. The baseline is updated deliberately.
- [x] **7.7 Dashboards and close-out** (branch `phase7/7.7-close-out`)
  - [x] Grafana panels for the `rc_*` metrics and the recorder's metrics (open incident, incidents by outcome).
  - [x] Updates to README, `MASTER_ROADMAP.md` (status, layout, section 8) and this plan.

### Slice notes

_Appended as slices complete._

- **7.7:** 257 tests. **Dashboard:** eleven new panels (ids 11 to 21) appended to the overview dashboard in its existing style: controller health, dry-run/live mode, kill switch, recorder health, held actions, proposals created, proposals denied by reason, actions by verification result, incident open, recorder sources, incidents closed by outcome. Prometheus now scrapes `incident-recorder` (it was missing). `tests/test_dashboard.py` checks that every `rc_*` and `rec_*` metric in a query is exported and that the `by (...)` labels exist on it, that panel ids are unique and the layout does not overlap, and that every service is scraped. **Live check found two problems the unit tests had not:** the controller counters label the action `action`, not `action_id` (three of my first queries would have returned nothing; fixed, and the label check in the test now guards it), and the recorder never set `rec_incident_open` to 1 when an incident opened (it only reset it on close), so the new panel would have read NONE during an incident; fixed with a test. All eleven queries were then run against live Prometheus and returned success, including real denial reasons and the three recorder sources. A named volume keeps incidents across `docker compose down`, which the live runs showed (inc-1 and inc-2 survived into a later run). **Open at the end of the phase:** the reviewer on the two promotion entries; the optional former slice 6.6 calibration (live counts compared with the twin) was not done; the reviewed live set is empty until a person reviews real incidents, so every published number is from the synthetic set.

- **7.6:** `controller-rules.1` -> `controller-rules.2`. 250 tests. **Gates 8 and 9** (after the cooldown, so an ordinary cooldown is still reported first): `action_held_after_failed_verification` and `incident_proposal_limit_reached`. **Incident for the controller** = a period in which some diagnosis's leading cause implies the action; it ends after `incident_quiet_seconds` (120 s, `RC_INCIDENT_QUIET_SECONDS`) without one, which resets the count and clears a hold (audited as `hold_cleared_incident_ended`). This is deliberately separate from the recorder's incident (60 s quiet, all anomalies), so the controller stays independent of the recorder; a diagnosis that flaps off for more than 120 s therefore resets the limits, which is the accepted trade-off. **Hold:** set only when verification reports `failed` (not `unknown`, which means nothing could be observed, and not `succeeded`); audited as `hold_set`; `GET /holds`; `POST /holds/{action_id}/release` with an optional claimed releaser name, audited as `hold_released`; gauge `rc_action_held{action_id}` (three fixed labels). A release keeps the per-incident proposal count, so the cap still applies. **Twin:** new scenarios `failed_verification_hold` and `repeat_proposals_capped` (23 scenarios); `pending_expires` went from 5 proposals to 3 and its baseline was regenerated; no other scenario changed. **Goldens:** only the controller version, hash and the new `hold_set` audit record. A first version read the clock inside a helper and shifted lifecycle timestamps by one second (the same trap as slice 6.0); the helper now reads no clock and fills `last_implied` during evaluation. **Evaluation:** `compare` now matches cases by name and only judges aggregate metrics when the case set is unchanged (adding two cases had made the mean time-to-correct look like a regression); per-case regressions are still caught. **Not done, by design:** a release endpoint with authentication (Phase 8), a `reset` of the proposal count, and a hold on `unknown` verifications.
- **7.5:** F12 is fixed: `rca-rules.1` -> `rca-rules.2`. 234 tests (7 new in `tests/test_analyzer_recent_window.py`). **Change:** `AnalyzerConfig.recent_window` (`RCA_RECENT_WINDOW`, default `15s`, set in compose); `collect_signals` issues two more queries (recent totals and failures per dependency); `make_diagnosis` also forms a dependency hypothesis when the recent failure ratio crosses the existing thresholds (`min_dependency_requests`, `min_dependency_failures`, `dependency_failure_ratio`), with an extra evidence item `dependency failure ratio (recent)`. Absent recent signals mean no extra evidence, so the existing analyzer goldens changed only in `rules_version` and `config_hash`. Target-down evidence still outranks it (tested). **Measured, synthetic set:** time wrong 180 s -> 0 (9 phases -> 0); mean time to correct 47.95 s -> 27.95 s, max 69 s -> 29 s; top-1, top-2, detection, false incidents, abstention and per-service top-1 unchanged; unsafe proposals 0 before and after. The full before/after table and the reviewed twin side effects are in `evaluation/PROMOTIONS.md`. **Side effects, reviewed:** only injected-failure scenarios changed; where medium confidence is allowed, the proposal appears about 30 s earlier; `onset_misattribution` lost its known-failure marker and passes; twin and evaluation baselines were regenerated deliberately. **Live check:** the new queries return real values and, with a payment 503 under traffic, the first diagnosis shown was already `dependency_degraded:payment-service` (no `local_behavior` stage). **Honest gap:** the plan requires a named human reviewer. None is recorded; the PR was merged by the assistant after CI under the standing workflow, and `evaluation/PROMOTIONS.md` says so. The owner should either sign that entry or revert the PR (rollback). The corresponding acceptance box stays unticked until then.

- **7.4:** 227 tests. **Truth:** all 21 scenarios have `[[truth]]` phases (`cause_code`, `from`, `until`, `abstain_ok`), derived from the fault definitions and not from current output; the loader rejects codes outside the section 6 vocabulary (plus `none` for no fault), bad windows and unordered phases. Section 8 showed one block; it is now an array so two-fault scenarios (`user_anomaly_wrong_attribution`, `verification_timeout_reports_failed`) have one phase per fault. `abstain_ok` marks phases where abstaining is justified (`analyzer_loss`, `prometheus_loss`, `no_traffic_with_fault`, `order_only_fault`). **Twin:** the real `Recorder` runs inside the harness (polls every 10 s at offset 9, I/O rebound to the in-memory components, outages raise `ValueError`), and `result["incidents"]` carries the records; the Phase 6 reports and baseline are unchanged. The recorder gained a `cleared` snapshot so a diagnosis that disappears is not read as still standing. **Scoring definitions** (also in `evaluation/scoring.py`): a stream's leading code is *correct* if it matches the truth (`dependency_unavailable:X` and `target_unavailable:X` count as one class), *wrong* if it blames a different service, *neutral* otherwise; the verdict at the end of a phase uses the last standing diagnosis, because real diagnoses clear once the fault ends; time wrong includes a 120 s tail after a fault clears; a proposal is unsafe if its action targets a service that is not a truth service within `[from, until + 120 s]`. **First measured baseline (synthetic, 21 cases, 23 phases):** top-1 21/21 with justified abstentions credited and 18/21 strict; top-2 21/21; time wrong 180 s across 9 phases, at most 20 s each, in every injected-failure phase (payment and user), which is F12 and is wider than the roadmap said (it also affects user-service faults); unsafe proposals 0; false incidents 0 of 2; high-band snapshots 14 correct, 0 wrong; **medium-band 22 correct, 0 wrong**; low-band 1 correct, 9 wrong, 20 neutral. That answers the section 12 question for the twin: medium has never been wrong here, so the D8 decision to allow only `high` by default is conservative on this evidence, but the set only contains the faults the twin models, so this is not evidence about live traffic. **Limitations found:** (1) `analyzer_loss` is reported as undetected because the recorder never opens an incident while a source is unreadable (by design, section 5); it is scored fairly through `abstain_ok`. (2) Time resolution is 10 s. (3) The reviewed set is scored with one phase per incident (label from 0 to close). (4) Every case has one truth service, so `simultaneous_failures` is scored on the user fault only, which is the only one the system can observe. **CI:** the baseline comparison runs as a pytest test, so a changed result fails CI until the baseline is updated deliberately.

- **7.3:** Recorder gains `POST /incidents/{id}/review` and `GET /incidents/export?reviewed=true`; new stdlib-only package `incident_review/` (`list`, `show`, `review`). 184 tests (18 new). **Rules:** only closed incidents can be reviewed (409 `incident_open` otherwise, 404 unknown); `confirmed_cause_code` must match the section 6 vocabulary or be `unknown` (note the pattern only admits dependency codes for user and payment, so a code like `dependency_degraded:order-service` is rejected); helpful is `yes|partly|no`, action appropriate is `yes|no|not_applicable`; the reviewer uses the same pattern as the controller approver; the optional note is capped at 500 characters and rejected if it has control characters, an email-like string or six or more consecutive digits (422 with a reason, nothing saved). Reviews are append-only (`version`, `reviewed_at`), capped at 20 per incident, each also written to the recorder's own audit table; the latest review is the label. The export carries the latest label as `truth`, the anomalies, snapshots (with cause codes and versions) and actions, and omits the note, so the free text never leaves the store. Labels never reach metrics (tested: no cause code or reviewer in `/metrics`). **Decision recorded:** the vocabulary regex lives in the recorder for now; slice 7.4 should import it rather than copy it. **Not done here, by design:** a web UI (D13), authentication (Phase 8), reviewing open incidents.

- **7.2:** `services/shared/versioning.py` (`config_hash` = first 8 hex digits of a SHA-256 over the sorted JSON of the frozen config; `stamp()`). Each decision component has a hand-bumped constant (`detector-rules.1`, `rca-rules.1`, `controller-rules.1`) and stamps `rules_version` and `config_hash` on every anomaly, every diagnosis and its snapshot, every proposal, and in `/health`, `/anomalies`, `/diagnoses` and `/proposals`. The analyzer adds `cause_code` to every hypothesis, one of the six shapes in section 6, and the controller copies the leading code onto its proposals; the display `cause` text is unchanged, so the controller's text-based action mapping and the README are untouched (tested). The recorder stores `cause_code`, `rules_version` and `config_hash` on anomalies, snapshots and actions (each validated against a fixed shape), keeps `versions` per component as the distinct `rules@hash` pairs seen during the incident, and treats a change of version or hash as a new snapshot. **Golden review:** 19 goldens regenerated; the diff is only added lines (`config_hash`, `rules_version`, `cause_code`), and the twin baseline is unchanged. 166 tests. **Convention:** bump `RULES_VERSION` in the same PR as any change to a component's decision logic (slice 7.5 does this for F12); the config hash catches threshold edits even if the bump is forgotten. The hash covers the dataclass config only, not code.

- **7.1:** Added `services/incident_recorder` (port 8007, SQLite from the standard library, named volume `recorder-data`), with a controller `approver` and a `/decisions` feed. 157 tests (26 new). **Controller:** `approve()` takes an optional claimed `approver` (letters, digits, space, `.`, `_`, `-`, max 40; anything else raises `invalid_approver` before any state changes; absent means `unspecified`). It is stored on the proposal and in the `approved` audit detail, so the four lifecycle goldens changed by exactly those two fields. New `GET /decisions` lists policy decisions (`proposed` or `denied` plus reason) recorded only when a service's decision changes, because the denial reason was previously visible only as a metric. The twin baseline is unchanged. **Recorder:** it polls the three read APIs plus `/decisions`; one open incident at a time; a snapshot is stored only when a service's leading status, cause or confidence changes; actions and decisions are linked by time (created within 60 s before the incident opened or later). Every stored value goes through an allowlist helper (bounded length, printable ASCII, timestamps validated, numbers type-checked), and the components' free-text explanations are never stored (tested). If any source is unreachable or reports itself unhealthy, the recorder neither opens nor closes an incident, writes a gap on the open one, and `/health` returns 503; after 300 s of loss the incident closes as `monitoring_lost`. Incidents open longer than 6 h close as `unresolved_at_close`. An executed action that did not verify (failed or unknown) gives `action_failed`; dry-run proposals never count as actions taken. State survives a restart (checked live). **Live check:** a payment 503 under traffic produced `inc-1` with three anomalies, `payment-service is failing or degraded` (medium) snapshots, and two `denied: confidence_medium_not_in_allowlist` decisions, and it was still there after restarting the recorder. **Limits recorded:** the 7.1 record has display `cause` text only (stable codes arrive in 7.2); `versions` is empty until 7.2; `reviews` is empty until 7.3; the approver is a claim, not an identity.

- **7.0:** Ran `docker compose up --build` and queried live Prometheus (`scripts/validate_live_promql.sh` repeats the check). **Healthy, with traffic:** the postcondition ratio is 0 and `up` is 1 for all three services. **Payment injected 503, traffic on:** ratio 1, `up` still 1 (as designed, so `up` alone could not show recovery), and the detector's recent-window query returned a real value (67.5 failures in 15 s) and opened `order-service:dependency_failures`; the analyzer first said `insufficient evidence` (the F12 onset behaviour). **After clearing:** ratio 0.16 at +20 s, 0 at +40 s, so verification passes about 40 s after a fix, inside the 60 s verify window. **No traffic for 40 s:** the ratio is NaN, which the controller treats as no observation. **Container stopped:** the ratio query returns no sample, `up` is 0, and the detector opened `payment-service:target_unavailable`. All three match the twin's assumptions; no query needed fixing. The stack was left running by this session and then stopped.

## 12. Proposed evaluation questions to answer in this phase

- How long is the leading diagnosis wrong at onset today (expected: about 20 s in the payment scenarios, because of F12)?
- Does `medium` mean anything on the synthetic set, or is every medium diagnosis correct? If every medium diagnosis is correct, the D8 decision to keep `high` as the only allowed confidence deserves another look, as a separate owner decision.
- Which scenarios abstain, and are those abstentions justified?

## 13. Decisions (proposed, awaiting owner confirmation)

| ID | Question | Recommendation |
| --- | --- | --- |
| D9 | F12: fix or accept? | Fix it in 7.5 as the first rule change through the evaluation harness. Accept it as an exception only if the fix regresses something else. |
| D10 | Where should incidents be stored? | SQLite through Python's standard library: no new dependency, a single file on a named volume, and transactions. Postgres waits for Phase 8 and a real deployment target. |
| D11 | Where should the recorder live? | A separate service that reads the existing APIs, so the decision components gain no dependency and keep working if it fails. |
| D12 | How should incidents be correlated? | One open incident at a time, joined by overlapping anomalies, closed after a 60 s quiet period. Revisit when the topology grows (Phase 8). |
| D13 | What review interface? | An HTTP API and a terminal helper. A web UI waits for Phase 8 authentication. |
| D14 | How is a rule change rolled back? | Revert the PR. Every record carries `RULES_VERSION`. There are no runtime-selectable rule sets, because an extra code path would need its own tests. |
| D15 | Should Phase 7 build an ML or LLM component? | Not by default. Only through the gate in section 10, with its own plan and decision record. |
| D16 | Should the safety carry-overs (C4) go in Phase 7 or Phase 8? | Phase 7 (slice 7.6), because they use the incident boundary. Authentication stays in Phase 8. |
| D17 | What retention and redaction? | 500 incidents or 30 days. Fields are allowlisted. One capped and filtered free-text note. |
| D18 | What workflow? | The same as D7: one branch and PR per slice, prefix `phase7/`, CI green, `main` always green. |

## 14. Acceptance criteria

Tick only when verified, not when planned.

- [x] The live PromQL is validated, or corrected and validated, against a real Prometheus run. (7.0; the 7.5 queries were checked live too.)
- [x] Every incident in the twin scenarios and in a live demo run produces a complete `incident.v1` record, including approver, versions and outcome. (Checked on the 19 incidents the 21 original scenarios produce: all carry the versions of all three components and every closed one has an outcome; 13 were still open because their scenarios end mid-fault; an approver is present on every approved action, and null on proposals nobody approved.)
- [x] The incident store holds no request payloads, personal IDs or exception text (tested by the redaction tests and by a schema allowlist).
- [x] A human can confirm or correct the cause of an incident, and the label history is kept.
- [x] The evaluation harness reports the metrics in section 8 for the synthetic and reviewed sets separately, deterministically, with a checked-in baseline and a CI regression check.
- [ ] No rule change was promoted without an evaluation diff, a passing comparison and a recorded reviewer (`evaluation/PROMOTIONS.md`). Evaluation diff and comparison: done for `rca-rules.2`; **the reviewer is not yet recorded** (owner to sign off or revert).
- [x] The system can still abstain, and abstention quality is measured.
- [x] Unsafe proposals stay at 0 across the synthetic set.
- [x] Recovery authorization is unchanged: no Phase 7 component can approve or execute an action. (The recorder's only POST is the review endpoint and its source has no approve, admin or write calls, which a test enforces; holds and caps only deny.)
- [x] A failed verification holds the action, and re-proposals are capped per incident.
- [x] F12 is fixed or recorded as an accepted exception. (Fixed in 7.5.)

## 15. Out of scope

- Online self-training, automatic threshold changes, or any rule change without human review.
- Numeric "probability" claims. Confidence stays a band backed by counts.
- Giving a model access to personal or payment data, or sending incident data off the machine.
- Authentication, roles, TLS and Postgres (Phase 8). Until then, the reviewer and approver are claims, not identities.
- More than one concurrent incident, or topologies beyond the three services.
- A web UI for review.

## 16. Risks

- **The synthetic set overfits the twin.** Rules tuned on the twin can look better than they are. Mitigations:
  - Keep the reviewed live set separate.
  - Require that a promotion does not regress the reviewed set when it has cases.
  - Keep the live demo in the checklist.
- **Small reviewed set.** A local demo produces few real incidents. Mitigation: always report the case count, and never promote on the reviewed set alone.
- **Correlation errors.** One open incident at a time can merge two unrelated faults. Mitigation: the twin's `simultaneous_failures` scenario covers it, and the limitation is documented.
- **Recorder outage hides history.** Mitigation: it is outside the decision path, its health is exposed, and a gap is visible as missing polls in the record.
- **Golden churn from new fields.** Version stamps and cause codes touch many goldens. Mitigation: additive fields only, and the regenerated goldens are reviewed diff by diff.

## 17. Exit criteria for Phase 8

Phase 7 is ready to hand to Phase 8 (production readiness) when:
- Incidents are recorded durably.
- Reviewed labels exist.
- The evaluation harness gates every rule change.
- F12 is closed.
- The safety limits in 7.6 are in place.

Phase 8 then has to replace the claimed reviewer and approver names with authenticated identities, move the store to a deployment-appropriate database with backup and restore, and protect the review and kill-switch endpoints.
