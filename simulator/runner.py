"""Run a scenario and judge it against its expectations."""
from __future__ import annotations

from typing import Any

from simulator.expect import evaluate, outcome
from simulator.harness import run_scenario


def run_and_check(scenario) -> dict[str, Any]:
    result = run_scenario(scenario)
    checks = evaluate(result, scenario)
    result["checks"] = checks
    result["outcome"] = outcome(checks, scenario)
    result["known_failure"] = scenario.known_failure
    result["finding"] = scenario.finding
    return result
