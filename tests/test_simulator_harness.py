"""Slice 6.2: the real components run end to end against the simulated world."""
import pytest

from simulator.harness import run_scenario
from simulator.scenario import Approval, FaultEvent, Scenario


def events(result, kind):
    return [e for e in result["events"] if e["type"] == kind]


def test_baseline_clean_is_quiet():
    result = run_scenario(Scenario(name="baseline_clean", duration_seconds=300))
    assert result["simulated"] is True
    assert events(result, "anomaly_opened") == []
    assert events(result, "diagnosis") == []
    assert result["final"]["proposals"] == []
    assert result["final"]["active_anomalies"] == []
    assert result["final"]["requests_offered"] == 602  # 301 ticks x 2 rps


def test_payment_injected_503_opens_anomalies_and_is_denied_by_confidence():
    scenario = Scenario(
        name="payment_injected_503",
        duration_seconds=240,
        faults=(FaultEvent(60, "payment", "unavailable"),),
        controller={"dry_run": False},
    )
    result = run_scenario(scenario)
    opened = {e["id"]: e["t"] for e in events(result, "anomaly_opened")}
    assert "order-service:dependency_failures" in opened
    assert "payment-service:elevated_error_rate" in opened
    # fault at 60, debounce 20 s, 10 s detector cycle
    assert 60 < opened["order-service:dependency_failures"] <= 120
    diag = [e for e in events(result, "diagnosis") if e["service"] == "order-service"]
    assert diag[-1]["cause"] == "payment-service is failing or degraded"
    assert diag[-1]["confidence"] == "medium"
    # F4: injected failures never drop `up`, so the controller denies on confidence
    reasons = {e["reason"] for e in events(result, "policy")}
    assert "confidence_medium_not_in_allowlist" in reasons
    assert result["final"]["proposals"] == []


def test_payment_target_down_proposes_approves_and_fails_to_clear():
    scenario = Scenario(
        name="payment_target_down",
        duration_seconds=300,
        faults=(FaultEvent(60, "payment", "target_down"),),
        approvals=(Approval(at=150),),
        controller={"dry_run": False},
    )
    result = run_scenario(scenario)
    created = events(result, "proposal_created")
    assert len(created) == 1 and created[0]["action_id"] == "clear_payment_failure"
    # target is down, so the action call cannot reach it
    assert [e["ok"] for e in events(result, "action_call")] == [False]
    final = result["final"]["proposals"][0]
    assert final["status"] == "failed" and final["result"] == "action_http_call_failed"


def test_runs_are_deterministic():
    scenario = Scenario(
        name="det", duration_seconds=200,
        faults=(FaultEvent(30, "payment", "target_down"),),
        approvals=(Approval(at=120),), controller={"dry_run": False},
    )
    assert run_scenario(scenario) == run_scenario(scenario)


def test_unknown_config_key_is_rejected():
    with pytest.raises(Exception):
        run_scenario(Scenario(name="bad", duration_seconds=5, detector={"nope": 1}))
