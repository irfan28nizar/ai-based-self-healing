"""Fit the calibration, test it on a held-out repetition and write the files.

    python -m calibration.report                      # reads calibration/measurements.json

Writes strategy/calibration.json (fitted on all repetitions), calibration/validation.json and
calibration/report.md. The validation fits on every repetition except the held-out one, then predicts
the held-out runs, so the reported error is not the fit's own error.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from calibration.fit import derive, fit, validate
from strategy.rank import rank


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--measurements", default="calibration/measurements.json")
    parser.add_argument("--calibration-out", default="strategy/calibration.json")
    parser.add_argument("--report-dir", default="calibration")
    args = parser.parse_args()
    data = json.loads(Path(args.measurements).read_text())
    episodes = data["episodes"]
    reps = sorted({e["rep"] for e in episodes})
    held_out = reps[-1]
    source = (f"fitted from {len(episodes)} live runs on the Compose stack ({len(reps)} repetitions, "
              f"{data['rate']} orders/s, fault applied {data['pre_seconds']} s before the action, {data['window_seconds']} s observed)")
    train = [e for e in episodes if e["rep"] != held_out]
    validation = validate(episodes, fit(train, version="fitted.holdout", source="held-out fit"), held_out_rep=held_out) if train else None
    final = fit(episodes, version="fitted.1", source=source)
    Path(args.calibration_out).write_text(json.dumps(final, indent=2) + "\n")
    Path(args.report_dir, "validation.json").write_text(json.dumps(validation, indent=2) + "\n")

    lines = ["# Simulation-to-reality report (slice 8.6)", "",
             f"Source: {source}.", "",
             "## Measured per fault and strategy", "",
             "| Fault | Strategy | Rep | Bad before action | Restored | Recovery (s) | Failed requests (45 s) | Downtime (s) |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for e in episodes:
        d = derive(e)
        lines.append(f"| {e['fault_class']} | {e['strategy']} | {e['rep']} | {e['fault_badness']:.2f} | {'yes' if d['restored'] else 'no'} | "
                     f"{d['recovery_seconds'] if d['recovery_seconds'] is not None else '-'} | {d['failed_requests']} | {e.get('downtime_s') if e.get('downtime_s') is not None else '-'} |")
    lines += ["", "## Fitted action models", "", "| Strategy | Restores health | Effect delay (s) | Downtime (s) | Residual badness | Risk (judgement) |", "| --- | --- | --- | --- | --- | --- |"]
    for name, a in final["actions"].items():
        lines.append(f"| {name} | {a['restores']} | {a['effect_delay_s']} | {a['downtime_s']} | {a['residual_badness']} | {a['risk']} |")
    lines += ["", "Fault badness (share of requests bad while the fault is active): "
              + ", ".join(f"{k} {v}" for k, v in final["fault_badness"].items())
              + ". CPU and memory keep a documented exposure floor (0.3 and 0.05) because users saw no harm; that floor is a design judgement, not a measurement."]
    if validation:
        lines += ["", f"## Held-out check (repetition {held_out} predicted from the other repetitions)", "",
                  f"- Runs compared: {validation['runs_compared']}; restored/not-restored predicted correctly: {validation['restored_agreement']}.",
                  f"- Mean absolute recovery-time error where both restored: {validation['mean_abs_recovery_error_seconds']} s.",
                  f"- Twin's top-ranked strategy equals the measured best: {validation['top1_agreement']} of {validation['top1_total']} fault classes.", "",
                  "| Fault | Twin's best | Measured best | Agree |", "| --- | --- | --- | --- |"]
        lines += [f"| {t['fault_class']} | {t['twin_best']} | {t['measured_best']} | {'yes' if t['agree'] else 'no'} |" for t in validation["top1"]]
        lines += ["", "| Fault | Strategy | Predicted restored | Measured restored | Predicted recovery (s) | Measured recovery (s) | Predicted failed | Measured failed |", "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        lines += [f"| {r['fault_class']} | {r['strategy']} | {r['predicted_restored']} | {r['measured_restored']} | {r['predicted_recovery_seconds']} | {r['measured_recovery_seconds']} | {r['predicted_failed_requests']} | {r['measured_failed_requests']} |" for r in validation["runs"]]
    lines += ["", "## Ranking with the fitted calibration", "", "| Fault | Winner | Order (best first) |", "| --- | --- | --- |"]
    for fault in final["fault_badness"]:
        result = rank(fault, calibration=final)
        lines.append(f"| {fault} | {result['winner']} | {', '.join(c['strategy'] for c in result['candidates'])} |")
    cpu = Path(args.report_dir, "cpu_check.json")
    if cpu.exists():
        c = json.loads(cpu.read_text())
        lines += ["", "## CPU effect of throttling (measured separately, `calibration/cpu_check.json`)", "",
                  f"Users saw no harm from the CPU fault, so the user-visible series above cannot show what throttling does. Measured directly on payment-service: baseline {c['baseline']} cores, "
                  f"with the fault {c['fault_only_35s']}, with the fault and throttling {c['fault_plus_throttle_35s']} (the controller's postcondition is under {c['throttle_postcondition_cores']}), after clearing {c['after_clearing_25s']}. "
                  "So throttling restores the resource postcondition but does not end the cause; the fitted model treats it as restoring because the user-visible and postcondition checks both hold."]
    lines += ["", "## Limits", "",
              "- Calibrated and tested on the same stack, same traffic shape and same host; no claim beyond it.",
              f"- {len(reps)} repetitions per combination; the spread is small only because the stack is deterministic, not because many runs were made.",
              "- A restart is timed with the same `docker compose restart` command the recovery agent runs, without the agent's HTTP hop.",
              "- Risk values and the CPU/memory exposure floor are judgements, not fitted."]
    Path(args.report_dir, "report.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[:6]))


if __name__ == "__main__":
    main()
