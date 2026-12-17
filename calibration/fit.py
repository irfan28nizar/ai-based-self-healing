"""Fit the twin's action models from live measurements and test the fit on held-out runs.

Pure: reads a measurements structure, returns calibration data and a report. Each episode is
``{"fault_class", "strategy", "rep", "fault_badness", "series", "rate", "downtime_s"}`` where
``series[k]`` is the share of requests that were bad (5xx, error or slower than 1 s) in second ``k``
after the action.
"""
from __future__ import annotations

import statistics
from typing import Any

from strategy.catalogue import FAULT_CLASSES, STRATEGIES
from strategy.rank import score
from strategy.simulate import RESTORED_BELOW, Outcome, simulate

STABLE_SECONDS = 5  # health must hold for the last five seconds of the window to count as restored
# User-visible harm is not measurable for a CPU or memory fault on this stack (the service keeps
# answering), so the model keeps a documented exposure floor: a saturated or bloated process has no
# headroom. This is a design judgement, not a measurement, and the report says so.
EXPOSURE_FLOOR = {"cpu": 0.3, "memory": 0.05}
# Risk is a judgement of how much harm a wrong application could do; it is not fitted.
RISK = {"wait": 0.0, "clear": 0.0, "restart": 0.1, "shed_load": 0.2, "throttle": 0.05, "fail_fast": 0.1}


def derive(episode: dict[str, Any]) -> dict[str, Any]:
    """Recovery time, restored flag and failed requests of one measured episode."""
    series = episode["series"]
    last_bad = max((k for k, value in enumerate(series) if value >= RESTORED_BELOW), default=-1)
    restored = last_bad < len(series) - STABLE_SECONDS
    return {
        "restored": restored,
        "recovery_seconds": float(last_bad + 1) if restored else None,
        "failed_requests": round(sum(series) * episode["rate"], 3),
        "tail_badness": round(statistics.fmean(series[-15:]), 3),
    }


def median(values: list[float], default: float) -> float:
    return round(statistics.median(values), 3) if values else default


def fit(episodes: list[dict[str, Any]], *, version: str, source: str) -> dict[str, Any]:
    fault_badness = {}
    for fault in FAULT_CLASSES:
        measured = [e["fault_badness"] for e in episodes if e["fault_class"] == fault]
        fault_badness[fault] = max(median(measured, 0.0), EXPOSURE_FLOOR.get(fault, 0.0))
    actions: dict[str, Any] = {}
    for strategy in STRATEGIES:
        mine = [e for e in episodes if e["strategy"] == strategy]
        derived = [derive(e) for e in mine]
        restored = [d for d in derived if d["restored"]]
        restores = bool(derived) and len(restored) / len(derived) >= 0.5
        downtime = median([e["downtime_s"] for e in mine if e.get("downtime_s") is not None], 0.0)
        delay = median([max(0.0, d["recovery_seconds"] - downtime) for d in restored], 1.0) if restores else 1.0
        residual = None
        if strategy != "wait" and not restores and derived:
            residual = median([d["tail_badness"] for d in derived if not d["restored"]], 1.0)
        actions[strategy] = {
            "restores": restores, "effect_delay_s": delay, "downtime_s": downtime,
            "residual_badness": 0.0 if restores else residual, "risk": RISK[strategy],
        }
    return {"version": version, "source": source, "fault_badness": fault_badness, "actions": actions}


def measured_outcome(episode: dict[str, Any]) -> Outcome:
    d = derive(episode)
    return Outcome(episode["strategy"], d["restored"], d["recovery_seconds"], d["failed_requests"],
                   float(episode.get("downtime_s") or 0.0), RISK[episode["strategy"]])


def validate(episodes: list[dict[str, Any]], calibration: dict[str, Any], *, held_out_rep: int) -> dict[str, Any]:
    """Predict each held-out run with a calibration fitted without it; report the errors."""
    rows, by_fault = [], {}
    for episode in (e for e in episodes if e["rep"] == held_out_rep):
        horizon = len(episode["series"])
        predicted = simulate(episode["fault_class"], episode["strategy"], calibration=calibration,
                             rate_per_second=episode["rate"], horizon_seconds=horizon)
        actual = measured_outcome(episode)
        by_fault.setdefault(episode["fault_class"], []).append((predicted, actual))
        both = predicted.recovery_seconds is not None and actual.recovery_seconds is not None
        rows.append({
            "fault_class": episode["fault_class"], "strategy": episode["strategy"],
            "predicted_restored": predicted.restored, "measured_restored": actual.restored,
            "predicted_recovery_seconds": predicted.recovery_seconds, "measured_recovery_seconds": actual.recovery_seconds,
            "recovery_error_seconds": round(predicted.recovery_seconds - actual.recovery_seconds, 1) if both else None,
            "predicted_failed_requests": predicted.failed_requests, "measured_failed_requests": actual.failed_requests,
        })
    top1 = []
    for fault, pairs in by_fault.items():
        best_predicted = min(pairs, key=lambda pair: (score(pair[0]), STRATEGIES.index(pair[0].strategy)))[0].strategy
        best_measured = min(pairs, key=lambda pair: (score(pair[1]), STRATEGIES.index(pair[1].strategy)))[1].strategy
        top1.append({"fault_class": fault, "twin_best": best_predicted, "measured_best": best_measured, "agree": best_predicted == best_measured})
    errors = [abs(r["recovery_error_seconds"]) for r in rows if r["recovery_error_seconds"] is not None]
    return {
        "held_out_rep": held_out_rep, "runs": rows, "top1": top1,
        "restored_agreement": sum(r["predicted_restored"] == r["measured_restored"] for r in rows),
        "runs_compared": len(rows),
        "mean_abs_recovery_error_seconds": round(statistics.fmean(errors), 2) if errors else None,
        "top1_agreement": sum(t["agree"] for t in top1), "top1_total": len(top1),
    }
