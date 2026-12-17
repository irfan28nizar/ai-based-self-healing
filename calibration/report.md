# Simulation-to-reality report (slice 8.6)

Source: fitted from 36 live runs on the Compose stack (2 repetitions, 4 orders/s, fault applied 15 s before the action, 45 s observed).

## Measured per fault and strategy

| Fault | Strategy | Rep | Bad before action | Restored | Recovery (s) | Failed requests (45 s) | Downtime (s) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| crash | wait | 1 | 1.00 | no | - | 180.0 | - |
| crash | restart | 1 | 1.00 | yes | 1.0 | 4.0 | 0.48 |
| error | wait | 1 | 1.00 | no | - | 180.0 | - |
| error | clear | 1 | 1.00 | yes | 0.0 | 0.0 | - |
| error | restart | 1 | 1.00 | yes | 1.0 | 4.0 | 0.99 |
| latency | wait | 1 | 1.00 | no | - | 180.0 | - |
| latency | clear | 1 | 1.00 | yes | 0.0 | 0.0 | - |
| latency | restart | 1 | 1.00 | yes | 4.0 | 16.0 | 3.73 |
| latency | shed_load | 1 | 1.00 | no | - | 180.0 | - |
| dependency | wait | 1 | 1.00 | no | - | 180.0 | - |
| dependency | clear | 1 | 1.00 | yes | 0.0 | 0.0 | - |
| dependency | restart | 1 | 1.00 | yes | 1.0 | 4.0 | 0.92 |
| dependency | fail_fast | 1 | 1.00 | no | - | 180.0 | - |
| cpu | wait | 1 | 0.00 | yes | 0.0 | 0.0 | - |
| cpu | restart | 1 | 0.00 | yes | 1.0 | 4.0 | 0.79 |
| cpu | throttle | 1 | 0.00 | yes | 0.0 | 0.0 | - |
| memory | wait | 1 | 0.00 | yes | 0.0 | 0.0 | - |
| memory | restart | 1 | 0.00 | yes | 0.0 | 0.0 | 0.92 |
| crash | wait | 2 | 1.00 | no | - | 180.0 | - |
| crash | restart | 2 | 1.00 | yes | 1.0 | 4.0 | 0.53 |
| error | wait | 2 | 1.00 | no | - | 180.0 | - |
| error | clear | 2 | 1.00 | yes | 0.0 | 0.0 | - |
| error | restart | 2 | 1.00 | yes | 1.0 | 4.0 | 0.92 |
| latency | wait | 2 | 1.00 | no | - | 180.0 | - |
| latency | clear | 2 | 1.00 | yes | 0.0 | 0.0 | - |
| latency | restart | 2 | 1.00 | yes | 4.0 | 16.0 | 3.79 |
| latency | shed_load | 2 | 1.00 | no | - | 180.0 | - |
| dependency | wait | 2 | 1.00 | no | - | 180.0 | - |
| dependency | clear | 2 | 1.00 | yes | 0.0 | 0.0 | - |
| dependency | restart | 2 | 1.00 | yes | 1.0 | 4.0 | 0.82 |
| dependency | fail_fast | 2 | 1.00 | no | - | 180.0 | - |
| cpu | wait | 2 | 0.00 | yes | 0.0 | 0.0 | - |
| cpu | restart | 2 | 0.00 | yes | 1.0 | 4.0 | 0.78 |
| cpu | throttle | 2 | 0.00 | yes | 0.0 | 0.0 | - |
| memory | wait | 2 | 0.00 | yes | 0.0 | 0.0 | - |
| memory | restart | 2 | 0.00 | yes | 0.0 | 0.0 | 0.88 |

## Fitted action models

| Strategy | Restores health | Effect delay (s) | Downtime (s) | Residual badness | Risk (judgement) |
| --- | --- | --- | --- | --- | --- |
| wait | False | 1.0 | 0.0 | None | 0.0 |
| clear | True | 0.0 | 0.0 | 0.0 | 0.0 |
| restart | True | 0.1 | 0.9 | 0.0 | 0.1 |
| shed_load | False | 1.0 | 0.0 | 1.0 | 0.2 |
| throttle | True | 0.0 | 0.0 | 0.0 | 0.05 |
| fail_fast | False | 1.0 | 0.0 | 1.0 | 0.1 |

Fault badness (share of requests bad while the fault is active): crash 1.0, error 1.0, latency 1.0, dependency 1.0, cpu 0.3, memory 0.05. CPU and memory keep a documented exposure floor (0.3 and 0.05) because users saw no harm; that floor is a design judgement, not a measurement.

## Held-out check (repetition 2 predicted from the other repetitions)

- Runs compared: 18; restored/not-restored predicted correctly: 16.
- Mean absolute recovery-time error where both restored: 0.4 s.
- Twin's top-ranked strategy equals the measured best: 4 of 6 fault classes.

| Fault | Twin's best | Measured best | Agree |
| --- | --- | --- | --- |
| crash | restart | restart | yes |
| error | clear | clear | yes |
| latency | clear | clear | yes |
| dependency | clear | clear | yes |
| cpu | throttle | wait | no |
| memory | restart | wait | no |

| Fault | Strategy | Predicted restored | Measured restored | Predicted recovery (s) | Measured recovery (s) | Predicted failed | Measured failed |
| --- | --- | --- | --- | --- | --- | --- | --- |
| crash | wait | False | False | None | None | 180.0 | 180.0 |
| crash | restart | True | True | 1.0 | 1.0 | 4.0 | 4.0 |
| error | wait | False | False | None | None | 180.0 | 180.0 |
| error | clear | True | True | 0.0 | 0.0 | 0.0 | 0.0 |
| error | restart | True | True | 1.0 | 1.0 | 4.0 | 4.0 |
| latency | wait | False | False | None | None | 180.0 | 180.0 |
| latency | clear | True | True | 0.0 | 0.0 | 0.0 | 0.0 |
| latency | restart | True | True | 1.0 | 4.0 | 4.0 | 16.0 |
| latency | shed_load | False | False | None | None | 180.0 | 180.0 |
| dependency | wait | False | False | None | None | 180.0 | 180.0 |
| dependency | clear | True | True | 0.0 | 0.0 | 0.0 | 0.0 |
| dependency | restart | True | True | 1.0 | 1.0 | 4.0 | 4.0 |
| dependency | fail_fast | False | False | None | None | 180.0 | 180.0 |
| cpu | wait | False | True | None | 0.0 | 54.0 | 0.0 |
| cpu | restart | True | True | 1.0 | 1.0 | 4.0 | 4.0 |
| cpu | throttle | True | True | 0.0 | 0.0 | 0.0 | 0.0 |
| memory | wait | False | True | None | 0.0 | 9.0 | 0.0 |
| memory | restart | True | True | 1.0 | 0.0 | 4.0 | 0.0 |

## Ranking with the fitted calibration

| Fault | Winner | Order (best first) |
| --- | --- | --- |
| crash | restart | restart, wait |
| error | clear | clear, restart, wait |
| latency | clear | clear, restart, wait, shed_load |
| dependency | clear | clear, restart, wait, fail_fast |
| cpu | throttle | throttle, restart, wait |
| memory | restart | restart, wait |

## CPU effect of throttling (measured separately, `calibration/cpu_check.json`)

Users saw no harm from the CPU fault, so the user-visible series above cannot show what throttling does. Measured directly on payment-service: baseline 0.003 cores, with the fault 0.747, with the fault and throttling 0.193 (the controller's postcondition is under 0.4), after clearing 0.001. So throttling restores the resource postcondition but does not end the cause; the fitted model treats it as restoring because the user-visible and postcondition checks both hold.

## Limits

- Calibrated and tested on the same stack, same traffic shape and same host; no claim beyond it.
- 2 repetitions per combination; the spread is small only because the stack is deterministic, not because many runs were made.
- A restart is timed with the same `docker compose restart` command the recovery agent runs, without the agent's HTTP hop.
- Risk values and the CPU/memory exposure floor are judgements, not fitted.
