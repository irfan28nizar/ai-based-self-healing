# Final Report: AI-Based Self-Healing System

Written for: the examiners. Every number below is generated from a checked-in measurement file by `python -m calibration.final_report`; the file is named beside each table. Synthetic (digital twin) results and live results are reported separately and never pooled. Automated tests passing at the time of writing: 431.

## 1. Detection: rule detector versus Isolation Forest (live)

Source: `ml/reports/live_comparison.json`. Each fault was injected on payment-service under steady traffic (3 orders/s), 3 repetitions per fault, watched for up to 90 s. MTTD is the time from injection to the first active anomaly from that detector (any service), averaged over the runs that detected.

| Fault | Rules: detected | Rules: MTTD (s) | Isolation Forest: detected | Isolation Forest: MTTD (s) |
| --- | --- | --- | --- | --- |
| crash | 3/3 | 27.5 | 3/3 | 27.5 |
| error | 3/3 | 30.9 | 1/3 | 68.4 |
| dependency_unavailable | 3/3 | 27.5 | 0/3 | - |
| latency_severe | 3/3 | 66.5 | 3/3 | 55.8 |
| latency_mild | 0/3 | - | 3/3 | 30.2 |
| cpu | 0/3 | - | 2/3 | 27.1 |
| memory | 0/3 | - | 3/3 | 28.2 |

**False positives.** Healthy soak of 600 s under the same traffic, polled every 5 s (about 120 polls): rule detector active in 0 polls, Isolation Forest active in 0 polls.

Note: this comparison was measured with `iforest.3` (two forests per service: all features, and a resource forest on request rate, CPU and memory; plus an envelope check that flags memory above 1.5x the highest healthy value, because an Isolation Forest cannot score beyond-range values higher than the range edge). It was trained on 3 hours of healthy traffic from a freshly restarted stack, with thresholds never below 1.05x the highest calibration score. Earlier versions (`iforest.1`, `iforest.2`) missed CPU and memory and were noisier.

Held-out healthy cycle (offline, `ml/models/iforest.3/metadata.json`), per service:

| Service | Threshold | Windows over threshold | Debounced false alerts |
| --- | --- | --- | --- |
| order-service | 0.663 | 0/182 | 0 |
| order-service#resource | 0.631 | 0/182 | 0 |
| payment-service | 0.681 | 0/182 | 0 |
| payment-service#resource | 0.626 | 3/182 | 1 |
| user-service | 0.691 | 0/182 | 0 |
| user-service#resource | 0.621 | 0/182 | 0 |

## 2. Recovery: live end-to-end runs through the whole loop

Source: `calibration/e2e.json`. For each fault the script injected it under steady traffic, waited for the controller's proposal, approved it with the admin token (the script plays the approver), and waited for verification. MTTR is first detection to verified recovery. Failed requests count requests that were 5xx, errored or slower than 1 s from injection to the end of the run.

| Fault | Rep | Detected (s) | Proposal (s) | Winner | Action | Status | MTTR (s) | Failed requests | Predicted / measured recovery (s) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| crash | 1 | 0.0 | 40.2 | restart | restart_payment_service | succeeded | 46.2 | 160.0 | 1.0 / 5.3 |
| error | 1 | 0.0 | 40.2 | clear | clear_payment_failure | succeeded | 70.2 | 164.0 | 0.0 / 30.1 |
| latency | 1 | 38.3 | 58.3 | clear | clear_payment_failure | succeeded | 26.1 | 236.0 | 0.0 / 5.0 |
| dependency | 1 | 0.0 | 40.2 | clear | clear_payment_failure | succeeded | 70.3 | 160.0 | 0.0 / 30.1 |
| cpu | 1 | 26.2 | 44.3 | throttle | throttle_payment_service | succeeded | 44.2 | 4.0 | 0.0 / 25.1 |
| memory | 1 | 28.1 | 40.2 | restart | restart_payment_service | succeeded | 18.1 | 4.0 | 1.0 / 5.6 |
| crash | 2 | 30.2 | 56.2 | restart | restart_payment_service | succeeded | 32.1 | 228.0 | 1.0 / 5.3 |
| error | 2 | 26.2 | 40.3 | clear | clear_payment_failure | succeeded | 40.3 | 160.0 | 0.0 / 25.1 |
| latency | 2 | 34.2 | 48.3 | clear | clear_payment_failure | succeeded | 20.1 | 196.0 | 0.0 / 5.0 |
| dependency | 2 | 0.0 | 40.2 | clear | clear_payment_failure | succeeded | 66.3 | 160.0 | 0.0 / 25.1 |
| cpu | 2 | 32.2 | 48.4 | throttle | throttle_payment_service | succeeded | 36.3 | 4.0 | 0.0 / 20.0 |
| memory | 2 | 24.2 | 38.3 | restart | restart_payment_service | succeeded | 20.1 | 4.0 | 1.0 / 5.7 |

- Detected: 12 of 12 runs. Proposal made: 12. Recovery verified: 12 of 12 executed proposals (recovery success rate 12/12).
- Mean MTTR over verified recoveries: 40.9 s. Mean failed requests per run: 123.3.
- Without recovery (calibration runs, `wait`): for the 8 runs where users were affected the fault was still hurting users when observation ended (faults persist until acted on); with the loop, bad seconds per run averaged 30.8.

## 3. Simulation-to-reality (live calibration and held-out check)

Source: `calibration/measurements.json` (36 live runs), `calibration/validation.json`, full tables in `calibration/report.md`.

- Restored versus not restored predicted correctly for 16 of 18 held-out runs.
- Mean absolute recovery-time error where both restored: 0.4 s.
- The twin's top-ranked strategy equalled the measured best for 4 of 6 fault classes.

| Fault | Twin's best | Measured best | Agree |
| --- | --- | --- | --- |
| crash | restart | restart | yes |
| error | clear | clear | yes |
| latency | clear | clear | yes |
| dependency | clear | clear | yes |
| cpu | throttle | wait | no |
| memory | restart | wait | no |

Disagreements are explained in `calibration/report.md`; for CPU and memory they come from the documented exposure floor (users saw no harm on this stack, but the twin treats a saturated process as unhealthy).

## 4. Recovery safety and the twin's regression set (synthetic)

Source: `evaluation/baselines/v1/synthetic.json` (SIMULATED: the Phase 6 digital twin, 25 cases). 
- Top-1 diagnosis 25/25, top-2 25/25, time wrong 0 s, missed detections 2 of 25 (justified), false incidents 0.
- **Unsafe proposals: 0**. Live: no unsafe action was executed in any run (every action was an allowlisted registry action approved with the token).

## 5. Fitted action models

Source: `strategy/calibration.json` (fitted.1). Fault badness: crash 1.0, error 1.0, latency 1.0, dependency 1.0, cpu 0.3, memory 0.05.

| Strategy | Restores health | Effect delay (s) | Downtime (s) | Residual badness | Risk (judgement) |
| --- | --- | --- | --- | --- | --- |
| wait | False | 1.0 | 0.0 | None | 0.0 |
| clear | True | 0.0 | 0.0 | 0.0 | 0.0 |
| restart | True | 0.1 | 0.9 | 0.0 | 0.1 |
| shed_load | False | 1.0 | 0.0 | 1.0 | 0.2 |
| throttle | True | 0.0 | 0.0 | 0.0 | 0.05 |
| fail_fast | False | 1.0 | 0.0 | 1.0 | 0.1 |

## 6. Limits and honest caveats

- Normal means the demo traffic; a very different harmless pattern can look unusual to the Isolation Forest, and idle periods are rare in training data.
- The learned detector's blind spots (for example error bursts, where one feature moves and the others dilute it) are shown in the table in section 1, not hidden; the rules cover them.
- The twin is calibrated and tested on the same stack with few repetitions; no claim is made beyond this stack.
- CPU and memory faults do not hurt users on this stack (requests still succeed), so the twin's exposure floor for them is a design judgement. They are still detected and recovered because a saturated or growing process is an early warning of a later crash, but the live runs do not show user harm being prevented.
- Risk values in the score are judgements, not fitted.
- The approver in the live runs is a script holding the admin token; a person approves in the demo.
- Three services, one incident at a time, one admin; production hardening is future work (`docs/FUTURE_WORK.md`).
