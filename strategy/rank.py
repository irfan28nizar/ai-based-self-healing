"""Score and rank candidate strategies (decision D23: a fixed weighted sum)."""
from __future__ import annotations

from typing import Any

from strategy.catalogue import CANDIDATES
from strategy.simulate import Outcome, load_calibration, simulate

RANKING_VERSION = "strategy.1"
# score = W_TIME * recovery_seconds + W_FAILED * failed_requests + W_RISK * risk; lower is better.
# A candidate that does not restore health inside the horizon is charged NOT_RESTORED_SECONDS
# instead of a recovery time, so it ranks below every candidate that does.
WEIGHTS = {"seconds": 1.0, "failed_requests": 0.5, "risk": 30.0, "not_restored_seconds": 500.0}


def score(outcome: Outcome) -> float:
    seconds = outcome.recovery_seconds if outcome.restored else WEIGHTS["not_restored_seconds"]
    return round(WEIGHTS["seconds"] * seconds + WEIGHTS["failed_requests"] * outcome.failed_requests + WEIGHTS["risk"] * outcome.risk, 3)


def rank(
    fault_class: str,
    *,
    available: set[str] | frozenset[str] | None = None,
    rate_per_second: float = 3.0,
    horizon_seconds: int = 180,
    self_clears_in_seconds: float | None = None,
    calibration: dict | None = None,
) -> dict[str, Any]:
    """Ranked outcomes of every available candidate. ``wait`` is always available."""
    calibration = calibration or load_calibration()
    candidates = [s for s in CANDIDATES[fault_class] if s == "wait" or available is None or s in available]
    rows = []
    for order, strategy in enumerate(candidates):
        outcome = simulate(
            fault_class, strategy, calibration=calibration, rate_per_second=rate_per_second,
            horizon_seconds=horizon_seconds, self_clears_in_seconds=self_clears_in_seconds,
        )
        rows.append((score(outcome), order, outcome))
    rows.sort(key=lambda item: (item[0], item[1]))  # ties keep catalogue order: deterministic
    ranked = [
        {
            "rank": index,
            "strategy": outcome.strategy,
            "score": value,
            "restores_health": outcome.restored,
            "predicted_recovery_seconds": outcome.recovery_seconds,
            "predicted_failed_requests": outcome.failed_requests,
            "predicted_downtime_seconds": outcome.downtime_seconds,
            "risk": outcome.risk,
        }
        for index, (value, _, outcome) in enumerate(rows, start=1)
    ]
    return {
        "ranking_version": RANKING_VERSION,
        "calibration": {"version": calibration["version"], "source": calibration["source"]},
        "fault_class": fault_class,
        "inputs": {"rate_per_second": rate_per_second, "horizon_seconds": horizon_seconds, "self_clears_in_seconds": self_clears_in_seconds},
        "weights": WEIGHTS,
        "winner": ranked[0]["strategy"],
        "candidates": ranked,
    }
