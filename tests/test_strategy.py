"""Phase 8 slices 8.4 and 8.5: strategy catalogue, twin simulation, ranking and classification."""
import json
from pathlib import Path

import pytest

from strategy import CANDIDATES, FAULT_CLASSES, STRATEGIES, STRATEGY_DOCS, classify, rank, simulate
from strategy.simulate import load_calibration


def test_every_fault_has_wait_and_only_known_strategies():
    assert FAULT_CLASSES == ("crash", "error", "latency", "dependency", "cpu", "memory")
    for fault, candidates in CANDIDATES.items():
        assert candidates[0] == "wait" and set(candidates) <= set(STRATEGIES), fault
    assert set(STRATEGY_DOCS) == set(STRATEGIES)
    for doc in STRATEGY_DOCS.values():
        assert set(doc) == {"trigger", "decision_rule", "execution", "verification"} and all(doc.values())


def test_calibration_covers_every_fault_and_strategy():
    calibration = load_calibration()
    assert set(calibration["fault_badness"]) == set(FAULT_CLASSES)
    assert set(calibration["actions"]) == set(STRATEGIES)


def test_ranking_is_deterministic():
    for fault in FAULT_CLASSES:
        assert json.dumps(rank(fault), sort_keys=True) == json.dumps(rank(fault), sort_keys=True)


def test_different_faults_pick_different_winners():
    winners = {fault: rank(fault)["winner"] for fault in FAULT_CLASSES}
    assert winners["crash"] == "restart" and winners["error"] == "clear"
    assert len(set(winners.values())) >= 2


def test_a_crash_cannot_be_fixed_by_anything_but_a_restart():
    ranked = rank("crash")["candidates"]
    assert [c["strategy"] for c in ranked] == ["restart", "wait"]
    assert ranked[0]["restores_health"] and not ranked[1]["restores_health"]


def test_waiting_wins_when_the_fault_ends_by_itself_before_any_action_would_help():
    # The fault is gone after one second: a restart (downtime and risk) cannot beat doing nothing.
    assert rank("crash", self_clears_in_seconds=1)["winner"] == "wait"
    # ...and does not win when the fault is expected to last.
    assert rank("crash")["winner"] == "restart" and rank("crash", self_clears_in_seconds=60)["winner"] == "restart"


def test_a_candidate_that_does_not_restore_ranks_below_every_one_that_does():
    for fault in FAULT_CLASSES:
        candidates = rank(fault)["candidates"]
        flags = [c["restores_health"] for c in candidates]
        assert flags == sorted(flags, reverse=True), fault


def test_unavailable_actions_are_left_out_but_wait_stays():
    result = rank("error", available={"clear"})
    assert [c["strategy"] for c in result["candidates"]] == ["clear", "wait"]
    assert [c["strategy"] for c in rank("crash", available=set())["candidates"]] == ["wait"]


def test_restart_costs_downtime_and_clear_does_not():
    calibration = load_calibration()
    restart = simulate("error", "restart", calibration=calibration)
    clear = simulate("error", "clear", calibration=calibration)
    assert restart.downtime_seconds > 0 == clear.downtime_seconds
    assert restart.failed_requests > clear.failed_requests and restart.recovery_seconds > clear.recovery_seconds


def test_failed_requests_scale_with_load():
    calibration = load_calibration()
    low = simulate("crash", "restart", calibration=calibration, rate_per_second=1)
    high = simulate("crash", "restart", calibration=calibration, rate_per_second=4)
    assert high.failed_requests == pytest.approx(4 * low.failed_requests)


def test_every_ranked_candidate_explains_itself():
    keys = {"rank", "strategy", "score", "restores_health", "predicted_recovery_seconds",
            "predicted_failed_requests", "predicted_downtime_seconds", "risk"}
    result = rank("latency")
    assert result["weights"] and result["calibration"]["version"] and result["ranking_version"]
    assert all(set(c) == keys for c in result["candidates"])
    assert [c["rank"] for c in result["candidates"]] == list(range(1, len(result["candidates"]) + 1))


def test_the_strategy_package_has_no_network_or_process_code():
    for path in Path("strategy").glob("*.py"):
        text = path.read_text()
        for forbidden in ("import httpx", "import requests", "import socket", "subprocess", "docker", "urllib", "os.system", "import random", "time.time"):
            assert forbidden not in text, (path, forbidden)


def hypothesis(code, signals=(), service="order-service"):
    return {"service": service, "hypotheses": [{"cause_code": code, "evidence": [{"signal": s} for s in signals]}]}


@pytest.mark.parametrize("diagnosis, expected", [
    (hypothesis("dependency_unavailable:payment-service"), ("crash", "payment-service")),
    (hypothesis("target_unavailable:payment-service", service="payment-service"), ("crash", "payment-service")),
    (hypothesis("dependency_degraded:payment-service", ["dependency p95 latency", "dependency target availability"]), ("latency", "payment-service")),
    (hypothesis("dependency_degraded:payment-service", ["dependency failure ratio", "dependency p95 latency"]), ("dependency", "payment-service")),
    (hypothesis("dependency_degraded:payment-service", ["dependency failure ratio"], service="payment-service"), ("error", "payment-service")),
    (hypothesis("cpu_saturation:user-service", service="user-service"), ("cpu", "user-service")),
    (hypothesis("memory_pressure:order-service", service="order-service"), ("memory", "order-service")),
])
def test_classification(diagnosis, expected):
    assert classify(diagnosis) == expected


@pytest.mark.parametrize("diagnosis", [{}, {"hypotheses": []}, hypothesis("insufficient_evidence"), hypothesis("multiple_targets_unavailable"), hypothesis("local_behavior:order-service")])
def test_unclassifiable_diagnoses_are_left_alone(diagnosis):
    assert classify(diagnosis) is None
