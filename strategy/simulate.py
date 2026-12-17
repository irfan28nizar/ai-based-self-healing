"""Simulate one candidate strategy against one fault on a virtual clock (1 s ticks)."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

CALIBRATION_PATH = Path(__file__).parent / "calibration.json"
RESTORED_BELOW = 0.02  # a second counts as healthy when fewer than 2 % of requests are bad


def load_calibration(path: Path = CALIBRATION_PATH) -> dict:
    return json.loads(Path(path).read_text())


@dataclass(frozen=True)
class Outcome:
    strategy: str
    restored: bool
    recovery_seconds: float | None  # None when health is not restored inside the horizon
    failed_requests: float
    downtime_seconds: float
    risk: float


def simulate(
    fault_class: str,
    strategy: str,
    *,
    calibration: dict,
    rate_per_second: float = 3.0,
    horizon_seconds: int = 180,
    self_clears_in_seconds: float | None = None,
) -> Outcome:
    """Deterministic: the same inputs always give the same outcome.

    Per second the share of requests that are bad (failed or too slow) is the fault's badness
    until the action takes effect, 1.0 while a restart has the process down, then the action's
    residual badness (0 when it restores health). A fault that ends by itself at
    ``self_clears_in_seconds`` is healthy from then on, whatever the strategy.
    """
    fault_badness = calibration["fault_badness"][fault_class]
    action = calibration["actions"][strategy]
    delay = action["effect_delay_s"]
    downtime = action["downtime_s"]
    restores = bool(action["restores"])
    residual = action["residual_badness"]
    # Ticks are whole seconds, so the action starts at the whole second of its delay and any downtime
    # occupies whole seconds from there (a 0.9 s restart costs one second).
    start = int(delay)
    end = start + math.ceil(downtime)
    failed = down = 0.0
    last_bad_second = -1
    for t in range(int(horizon_seconds)):
        if self_clears_in_seconds is not None and t >= self_clears_in_seconds:
            badness = 0.0
        elif strategy == "wait" or t < start:
            badness = fault_badness
        elif t < end:
            badness = 1.0
            down += 1
        elif restores:
            badness = 0.0
        else:
            badness = fault_badness if residual is None else float(residual)
        failed += rate_per_second * badness
        if badness >= RESTORED_BELOW:
            last_bad_second = t
    restored = last_bad_second < int(horizon_seconds) - 1
    recovery = float(last_bad_second + 1) if restored else None
    return Outcome(strategy, restored, recovery, round(failed, 3), down, float(action["risk"]))
