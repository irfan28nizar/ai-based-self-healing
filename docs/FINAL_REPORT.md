# Final Report: AI-Based Self-Healing System

Written for: the examiners. Every number below is generated from a checked-in measurement file by `python -m calibration.final_report`; the file is named beside each table. Synthetic (digital twin) results and live results are reported separately and never pooled. Automated tests passing at the time of writing: 431.

## 1. Detection: rule detector versus Isolation Forest (live)

Source: `ml/reports/live_comparison.json`. Each fault was injected on payment-service under steady traffic (3 orders/s), 2 repetitions per fault, watched for up to 90 s. MTTD is the time from injection to the first active anomaly from that detector (any service), averaged over the runs that detected.

| Fault | Rules: detected | Rules: MTTD (s) | Isolation Forest: detected | Isolation Forest: MTTD (s) |
| --- | --- | --- | --- | --- |
| crash | 2/2 | 25.1 | 2/2 | 32.2 |
| error | 2/2 | 30.2 | 0/2 | - |
| dependency_unavailable | 2/2 | 28.2 | 0/2 | - |
| latency_severe | 2/2 | 68.5 | 2/2 | 36.2 |
| latency_mild | 0/2 | - | 2/2 | 27.2 |
| cpu | 0/2 | - | 2/2 | 28.1 |
| memory | 0/2 | - | 0/2 | - |

**False positives.** Healthy soak of 300 s under the same traffic, polled every 5 s (about 60 polls): rule detector active in 0 polls, Isolation Forest active in 0 polls.

Note: the comparison table above was measured with `iforest.1` (one forest per service). `iforest.2` adds a second, resource forest (request rate, CPU, memory) per service. It was probed live afterwards: a CPU fault on payment scored 0.74 against a 0.64 threshold (detected), a memory fault was missed by the forests (an Isolation Forest scores values beyond the healthy range no higher than its edge), so a plain envelope check was added: memory above 1.5x the highest healthy value is anomalous (payment memory 299 MB against about 50 MB was detected and recovered by an approved restart), and the resource forests also flag services whose memory has not warmed up to the training baseline and any idle stack, so they are noisier than the all-feature forests.

Held-out healthy cycle (offline, `ml/models/iforest.2/metadata.json`), per service:

| Service | Threshold | Windows over threshold | Debounced false alerts |
| --- | --- | --- | --- |
| order-service | 0.657 | 4/61 | 1 |
| order-service#resource | 0.582 | 12/61 | 3 |
| payment-service | 0.692 | 0/61 | 0 |
| payment-service#resource | 0.640 | 0/61 | 0 |
| user-service | 0.651 | 3/61 | 1 |
| user-service#resource | 0.582 | 8/61 | 1 |

## 2. Recovery: live end-to-end runs through the whole loop

Source: `calibration/e2e.json`. For each fault the script injected it under steady traffic, waited for the controller's proposal, approved it with the admin token (the script plays the approver), and waited for verification. MTTR is first detection to verified recovery. Failed requests count requests that were 5xx, errored or slower than 1 s from injection to the end of the run.

| Fault | Rep | Detected (s) | Proposal (s) | Winner | Action | Status | MTTR (s) | Failed requests | Predicted / measured recovery (s) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| crash | 1 | 30.2 | 40.3 | restart | restart_payment_service | succeeded | 16.1 | 164.0 | 1.0 / 5.3 |
| error | 1 | 38.2 | 52.3 | clear | clear_payment_failure | succeeded | 44.3 | 208.0 | 0.0 / 30.1 |
| latency | 1 | 38.3 | 52.4 | clear | clear_payment_failure | succeeded | 20.1 | 208.0 | 0.0 / 5.0 |
| dependency | 1 | 28.2 | 52.4 | clear | clear_payment_failure | succeeded | 54.3 | 208.0 | 0.0 / 30.1 |
| cpu | 1 | not detected | - | - | - | no_proposal | - | 8.0 | - |
| memory | 1 | not detected | - | - | - | no_proposal | - | 8.0 | - |
| crash | 2 | 28.3 | 42.3 | restart | restart_payment_service | succeeded | 20.1 | 168.0 | 1.0 / 5.3 |
| error | 2 | 26.2 | 50.4 | clear | clear_payment_failure | succeeded | 54.3 | 204.0 | 0.0 / 30.1 |
| latency | 2 | 34.3 | 52.4 | clear | clear_payment_failure | succeeded | 24.1 | 208.0 | 0.0 / 5.0 |
| dependency | 3 | 0.0 | 22.2 | restart | restart_payment_service | succeeded | 28.3 | 92.0 | 1.0 / 5.7 |
| cpu | 3 | 0.0 | 24.2 | throttle | throttle_payment_service | succeeded | 44.5 | 4.0 | 0.0 / 20.1 |
| memory | 3 | 0.0 | - | - | - | no_proposal | - | 4.0 | - |
| memory | 4 | 0.0 | 40.2 | restart | restart_payment_service | succeeded | 46.2 | 4.0 | 1.0 / 5.7 |

- Detected: 11 of 13 runs. Proposal made: 10. Recovery verified: 10 of 10 executed proposals (recovery success rate 10/10).
- Mean MTTR over verified recoveries: 35.2 s. Mean failed requests per run: 114.5.
- Without recovery (calibration runs, `wait`): for the 8 runs where users were affected the fault was still hurting users when observation ended (faults persist until acted on); with the loop, bad seconds per run averaged 28.6.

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
- CPU and memory faults do not hurt users here; the twin's exposure floor for them is a design judgement.
- Risk values in the score are judgements, not fitted.
- The approver in the live runs is a script holding the admin token; a person approves in the demo.
- Three services, one incident at a time, one admin; production hardening is future work (`docs/FUTURE_WORK.md`).
