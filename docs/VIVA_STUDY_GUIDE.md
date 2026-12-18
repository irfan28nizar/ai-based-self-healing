# Viva Study Guide: modules, technologies and likely questions

Written for: the project owner, to prepare for the viva. Read [SYSTEM_AND_TECH_STACK.md](SYSTEM_AND_TECH_STACK.md) first for the picture; this guide is for learning each part well enough to explain and defend it. Measured numbers are in [FINAL_REPORT.md](FINAL_REPORT.md), so quote them from there and say how many runs they come from.

## 0. The 60-second answer

"A three-service application is monitored by Prometheus. Two detectors watch it: hand-written rules and an Isolation Forest trained on healthy behaviour. An analyzer turns the anomaly into a ranked cause. For that cause, a digital twin simulates every recovery strategy, ranks them with a fixed score, and the controller proposes the winner. A human approves; the action is applied, either an HTTP call to the service's own bounded endpoint or a container restart by a host-side agent; and Prometheus verifies that the fault is gone. Everything is recorded, and safety gates (dry-run, approval, kill switch, caps, holds) apply throughout."

## 1. Study order

1. The loop (section 0 and the worked incident in the system document).
2. Prometheus basics: counter, gauge, histogram, `rate`, `increase`, `histogram_quantile`, `up`.
3. Rule detector: the rules, debouncing, why a "recent window".
4. Isolation Forest: the idea, training on healthy data, threshold, limits.
5. Analyzer: evidence, cause codes, confidence bands.
6. Controller: gates, registry, dry-run, approval, verification.
7. Recovery agent: why host-side, what it can and cannot do.
8. Strategy simulation and scoring: the formula and why.
9. Digital twin and evaluation: deterministic baselines, versioned rules.
10. Calibration and honest limits.

## 2. Concepts you must be able to explain

### 2.1 Observability and Prometheus

- **Metric types.** A *counter* only goes up (`http_requests_total`); a *gauge* goes up and down (`up`, memory); a *histogram* counts observations in buckets (`http_request_duration_seconds_bucket`) so that percentiles can be computed.
- **Pull model.** Prometheus scrapes each service's `/metrics` on an interval (here a few seconds), instead of services pushing.
- **PromQL used here.** `rate(x[30s])` per-second rate; `increase(x[2m])` growth over a window; `histogram_quantile(0.95, sum by (le) (rate(..._bucket[2m])))` the 95th-percentile latency; `up{job="payment-service"}` is 1 if the last scrape worked.
- **Why the metrics endpoint stays up during injected faults.** Otherwise Prometheus would see "down" for every fault and could not tell a crash (process gone) from an error burst (process alive but failing). A real crash makes `up` 0.
- **Why the 5xx ratio is the postcondition** and `up` alone is not: a service with an injected failure is still "up".

### 2.2 Rule-based detection

- Rules: target down; 5xx share at least 25 % with at least 3 requests; p95 latency at least 1 s; at least 2 dependency failures.
- **Debouncing**: an anomaly opens only after the condition persists 20 s and resolves after 30 s of normal. This prevents flapping on a blip. The cost is a delay, so mean time to detect (MTTD) is about 25-35 s for hard faults.
- **Limits**: rules only see what someone wrote down. A mild slowdown below 1 s, CPU saturation or memory growth never trips them.

### 2.3 Isolation Forest (the machine-learning part)

**Training note:** `iforest.3` was trained on 3 hours of healthy traffic with a threshold margin of 1.05x the highest calibration score; live it detected memory 3/3, mild latency 3/3, CPU 2/3, crash and severe latency 3/3, but error 1/3 and dependency 0/3, so the two detectors complement each other (rules catch error and dependency). No false positives in a 10-minute healthy soak.

**Version note:** the shipped model is `iforest.3` with two forests per service (all features, and a resource forest on request rate, CPU and memory). `iforest.1` missed CPU because the score saturated; `iforest.3` detects it live (0.74 vs threshold 0.64). Memory is caught by a simple envelope check (memory above 1.5x the highest healthy value), because an Isolation Forest cannot score beyond-range values higher than the range edge; this is a threshold rule, not machine learning, and you should say so. The resource forests give more false alarms. Be ready to say this honestly.

- **Idea.** Pick a random feature and a random split value, repeat to build a tree. Unusual points sit in sparse regions and get isolated after few splits. The anomaly score is derived from the average path length over many trees (200 here). Short path means high score.
- **Unsupervised, trained on healthy data only.** It learns what normal looks like; it never sees a fault. That is why no labelled failures are needed.
- **Features** are per service and per 30 s window: request rate, error ratio, p95 latency, CPU cores, memory, and dependency failure rate (order-service only).
- **Training/validation split by traffic cycle**: healthy traffic repeats a 10-minute cycle (idle, low, medium, high); four cycles train the model, one calibrates the threshold, one is held out to report false positives. Splitting by whole cycles avoids leakage between neighbouring windows.
- **Threshold**: chosen from healthy data only, as the lowest grid percentile of the calibration scores that gives no debounced alert (two consecutive windows over the threshold).
- **Findings you should know and be able to defend** (they show you understand the model):
  1. An Isolation Forest cannot see a feature that is constant in healthy data (the error ratio is always 0). A tiny seeded jitter is added to such training columns only, and recorded in the metadata.
  2. Scores saturate outside the training range, so a feature moving far away is not scored much higher than one moving a little, and one moving feature is diluted by the others. This is why the learned detector misses error bursts that the rules catch, and why it catches CPU and mild latency drift that the rules miss.
  3. A period with no traffic is rare in the training data, so a long idle period can score as unusual. Evaluations therefore run under steady traffic.
- **Why both detectors?** They fail differently. Rules are exact and fast for the faults they know; the model generalises to things nobody wrote a rule for. The comparison table in the report is the evidence.
- **Persistence and security**: the model is saved with joblib (a pickle format), so model files must be trusted; they come from the repository and the loader checks the scikit-learn version and the feature list.

### 2.4 Root-cause analysis

- Inputs: active anomalies plus Prometheus evidence over a 2 minute window and a 15 s recent window.
- Output: ranked hypotheses, each with a `cause_code` (`dependency_unavailable:payment-service`, `dependency_degraded:payment-service`, `target_unavailable:x`, `cpu_saturation:x`, `memory_pressure:x`, `local_behavior:order-service`, `insufficient_evidence`), a confidence band, and numeric evidence with the PromQL that produced it.
- **Confidence bands are not probabilities.** High means a hard fact (the target is down and calls to it fail); medium means supporting evidence without proof (a dependency is failing or slow, or only the learned detector sees it); low means weak.
- **Why the recent window (F12)**: right after a fault starts, the 2-minute failure ratio is still diluted by healthy history, so order-service was blamed for about 20 s before the dependency was named. The 15 s window fixed that; the twin and evaluation measured the improvement (time wrong 180 s to 0 s).

### 2.5 The controller and its safety gates

- Know the gate list from the system document by heart, and why each exists.
- **Dry-run**: default; produces proposals only. **Approval**: a person with the admin token approves a specific proposal. **Kill switch**: stops everything immediately. **Cooldown, cap and hold**: stop an action from being repeated blindly.
- **Registry**: only listed actions exist; adding one means adding it to the registry, its verification query, the evaluation's action table and tests. A test checks the tables stay in step.
- **Verification**: the postcondition is queried from Prometheus; the HTTP call returning 200 is never treated as success.
- **Why an admin token and not users and roles**: the owner is the only admin; multiple users and roles are documented as future work.

### 2.6 The recovery agent (container restart)

- Restarting a container needs Docker access. Mounting the Docker socket into a container would give that container control of the host, so a small process runs **on the host** instead and exposes one restricted endpoint.
- Restrictions: allowlist of three containers, one fixed command with no shell, token, one restart per service per 30 s, own kill switch, audit log of every request, no token in logs.
- The controller reaches it through `host.docker.internal`.

### 2.7 Strategies, the twin and scoring

- **Strategies**: `wait`, `clear` (remove the injected failure through the service's own endpoint), `restart`, `shed_load` (refuse part of the load), `throttle` (cap CPU work), `fail_fast` (order-service stops waiting on a failing dependency).
- **Not all apply to all faults.** A crashed container cannot be cleared, only restarted; the catalogue lists the candidates per fault.
- **The score**: `1.0 × recovery seconds + 0.5 × failed requests + 30 × risk`. Recovery time and failed requests are the two things a user feels; risk penalises a strategy that could do harm if applied wrongly. A strategy that never restores health is charged 500 s so it ranks last. The weights are fixed and written in code and report, not tuned per case.
- **Determinism**: the simulation has no randomness or wall clock, so the same state gives the same ranking, which makes it testable.
- **Calibration**: the action models (does it restore, delay, downtime, residual harm) are fitted from live runs; the held-out check predicts a repetition that the fit did not see and reports the error and whether the twin's top choice matched the measured best.
- **What the twin is not**: it is not a full emulation of the services. It is a bounded, calibrated model of recovery actions. Be ready to say so.

### 2.8 Testing and versioning

- About 400 tests: unit tests, API tests, characterization ("golden") tests that pin decision output, twin scenario baselines and evaluation baselines.
- **Why version the rules**: a change to decision logic must be visible and reviewed. `RULES_VERSION` and a hash of the configuration are stamped on every anomaly, diagnosis and proposal; `evaluation/PROMOTIONS.md` records each change with evidence.
- **Workflow**: one branch and pull request per slice, CI must pass, then merge.

## 3. Module map (where to look in the repository)

| Path | What it is | Be able to say |
| --- | --- | --- |
| `services/user`, `order`, `payment` | the application | what each does, the call chain |
| `services/shared/failure_control.py` | faults and mitigations | the six fault modes and three mitigations, bounds, auto-expiry |
| `services/shared/observability.py` | metrics helpers | which metrics exist |
| `services/shared/auth.py` | admin token | constant-time compare, 503 if unset, 401 if wrong |
| `services/anomaly_detector` | rule detector | the four rules, debounce |
| `ml/` | features, collection, traffic, model, training | the pipeline from data to model |
| `services/ml_detector` | learned detector service | score, threshold, top features, debounce |
| `services/root_cause_analyzer` | diagnosis | evidence, cause codes, bands |
| `strategy/` | catalogue, classify, simulate, rank | the formula and candidates |
| `calibration/` | live measurement and fitting | how the action models are fitted and validated |
| `services/recovery_controller` | proposals, gates, actions, verification | the gates, registry, selection |
| `recovery_agent/` | host-side restart | why host-side and what it restricts |
| `services/incident_recorder` | incident records | what an incident contains |
| `incident_review/` | human review CLI | how labels enter the evaluation |
| `simulator/` | digital twin of the whole loop | deterministic scenarios with expected outcomes |
| `evaluation/` | scoring of diagnoses | the metrics and the unsafe-proposal rule |
| `monitoring/` | Prometheus and Grafana config | provisioned dashboards |
| `tests/` | automated tests | goldens and baselines |
| `PHASE*_PLAN.md`, `MASTER_ROADMAP.md` | the plan history | how the project was staged |

## 4. Likely questions and short answers

**Why Isolation Forest?** It is unsupervised, needs no labelled failures, is cheap to train and score, and is a standard choice for tabular anomaly detection; the design document named it. We train on healthy behaviour only.

**Why not just thresholds?** Thresholds are exactly what the rule detector is. They miss anything nobody anticipated. The learned model detected CPU saturation and mild latency drift that the thresholds missed, and it missed error bursts that the thresholds caught; hence both.

**How did you choose the threshold, and what is your false-positive rate?** From healthy data only (a calibration cycle), with a rule of "no debounced alert". The false-positive rate on a held-out healthy cycle and in a live healthy soak is in the report; quote the run counts.

**How do you know the model is not just memorising?** The healthy data is split by whole traffic cycles into train, calibrate and test, so the test cycle is never seen; the report gives the held-out numbers.

**What if the traffic pattern changes?** A very different pattern can look anomalous. This is stated as a limit; the remedy is retraining on new healthy data, which is documented, not automatic (online self-training is out of scope).

**What is the digital twin here?** Two things: the Phase 6 twin runs the real decision code on a deterministic model of the services for regression testing, and the strategy simulator predicts the outcome of each candidate recovery before the controller chooses.

**How do you know the simulation is right?** We measured every fault and strategy on the live stack, fitted the action models, then predicted a held-out repetition and compared. The report gives the error and top-1 agreement, and says it is calibrated and tested on the same stack only.

**Why a human approval step?** Self-healing that acts without oversight can make an outage worse. Approval, dry-run, the kill switch and verification make every action reviewable and reversible.

**How does the system know the recovery worked?** It queries Prometheus: the target is up and the service's 5xx ratio is 0 over a window; for CPU, that CPU use dropped. It never trusts the action's HTTP status.

**Why is the restart done outside Docker?** Giving a container the Docker socket gives it control of the host. The host-side agent exposes one verb for three named containers with a token, rate limit and audit.

**What happens if the detector, analyzer or Prometheus is down?** Each component reports unhealthy; the controller refuses to propose on unhealthy inputs; the recorder never opens or closes incidents on unreadable data and writes a gap. Failing safe means doing nothing.

**What if two things fail at once?** The analyzer reports `multiple_targets_unavailable` at medium confidence and the controller does not act without confidence high and a mapped action; one incident at a time is a stated limit.

**What did you not build and why?** PostgreSQL, an API gateway, a React front end, Kubernetes, user roles and TLS: not needed for a single-host demonstration, listed in `docs/FUTURE_WORK.md`.

**What would you do next?** Per-service tuned models with periodic retraining, richer fault classes, learning the action models continuously, a real orchestrator such as Kubernetes, authenticated roles, and a bigger topology.

**What was the hardest finding?** That the learned detector and the rules are complementary, and that a single-feature fault is diluted in a multi-feature forest. Say how you found it (synthetic experiments, then live comparison) and that you changed the design, not the numbers.

**Where could the results mislead?** Calibration and test on the same stack; few repetitions; healthy equals demo traffic. Say this before being asked.

## 5. Terms glossary

- **Anomaly**: a detector's statement that something is unusual (not necessarily a fault).
- **Diagnosis**: the analyzer's ranked explanation of an anomaly.
- **Proposal**: the controller's suggested action, with the reason, the ranking and its status (`dry_run`, `pending`, `approved`, `executing`, `succeeded`, `failed`, `expired`, `denied`).
- **Postcondition**: the Prometheus check that proves the action worked.
- **MTTD**: mean time to detect, fault onset to first anomaly. **MTTR**: mean time to recover, detection to verified recovery.
- **False positive**: an anomaly raised when nothing was wrong.
- **Debounce**: requiring a condition to persist (and to clear) before changing state.
- **Golden test**: a stored expected output; changes need deliberate regeneration and review.
- **Baseline**: the stored result of a scenario set against which new runs are compared.
- **Calibration**: fitting model parameters to measurements.
- **Held-out**: data not used for fitting, used only to check predictions.

## 6. Demonstration checklist

Rehearse [DEMO.md](DEMO.md) once end to end; know the one-line explanation of each panel; have the report open; know how to engage the kill switch (`POST /kill-switch`), and what to do if a step fails (the demo document lists recoveries for each).
