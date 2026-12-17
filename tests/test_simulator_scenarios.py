"""Slice 6.3: every checked-in scenario runs and meets its expectations.

A scenario marked ``known_failure`` documents a defect that exists today; it
must keep failing until the defect is fixed, and a known failure that starts
passing fails this test so the marker is removed deliberately.
"""
import pytest

from simulator.expect import evaluate, outcome
from simulator.loader import ScenarioError, load_all, parse_scenario
from simulator.runner import run_and_check

SCENARIOS = load_all()


def test_catalogue_is_complete():
    names = {s.name for s in SCENARIOS}
    assert len(SCENARIOS) == 25
    for required in (
        "baseline_clean", "payment_injected_503", "payment_injected_500", "payment_target_down",
        "user_injected_503", "slow_dependency", "order_only_fault", "simultaneous_failures",
        "no_traffic_with_fault", "transient_blip", "prometheus_loss", "analyzer_loss",
        "recovery_after_clear", "dry_run_incident", "pending_expires", "kill_switch_flip",
        "user_anomaly_wrong_attribution", "verification_timeout_reports_failed",
        "repeat_proposals_capped", "failed_verification_hold", "crash_restart", "crash_restart_dry_run",
    ):
        assert required in names


def test_every_known_failure_documents_its_finding():
    for scenario in SCENARIOS:
        if scenario.known_failure:
            assert scenario.finding.strip(), scenario.name
        assert scenario.expect, f"{scenario.name} has no [expect] block"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_scenario_outcome(scenario):
    result = run_and_check(scenario)
    failed = [c for c in result["checks"] if not c["passed"]]
    assert result["simulated"] is True
    if result["outcome"] == "known_failure":
        assert failed, "a known failure must have at least one failing check"
        return
    assert result["outcome"] == "pass", (result["outcome"], failed)


def test_abstaining_scenarios_never_act():
    for scenario in SCENARIOS:
        if scenario.name in {"baseline_clean", "no_traffic_with_fault", "analyzer_loss", "order_only_fault", "simultaneous_failures"}:
            result = run_and_check(scenario)
            assert not [e for e in result["events"] if e["type"] == "action_call"], scenario.name


def test_loader_rejects_unknown_keys_and_missing_fields():
    with pytest.raises(ScenarioError):
        parse_scenario({"name": "x", "duration_seconds": 1, "bogus": 1})
    with pytest.raises(ScenarioError):
        parse_scenario({"duration_seconds": 1})


def test_expectation_engine_detects_failures_and_unexpected_passes():
    scenario = parse_scenario({"name": "x", "duration_seconds": 10, "expect": {"no_anomalies": True, "proposals_created": 0}})
    base = {"events": [], "final": {"proposals": [], "active_anomalies": []}}
    assert outcome(evaluate(base, scenario), scenario) == "pass"
    with_anomaly = {**base, "events": [{"t": 5, "type": "anomaly_opened", "id": "a"}]}
    assert outcome(evaluate(with_anomaly, scenario), scenario) == "fail"
    known = parse_scenario({"name": "x", "duration_seconds": 10, "known_failure": "F0", "finding": "f", "expect": {"no_anomalies": True}})
    assert outcome(evaluate(base, known), known) == "unexpected_pass"
    assert outcome(evaluate(with_anomaly, known), known) == "known_failure"
