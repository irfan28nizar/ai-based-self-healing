"""Phase 8 slice 8.5: the controller proposes the twin's winning strategy (controller-rules.4)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from services.incident_recorder.main import clean_action
from services.recovery_controller import main as rc

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def diag(code, service="order-service", confidence="medium", signals=()):
    return {"service": service, "status": "diagnosed", "related_anomaly_ids": ["x"],
            "hypotheses": [{"cause": f"{code.partition(':')[2] or 'unknown'} cause text", "cause_code": code, "confidence": confidence, "evidence": [{"signal": s} for s in signals]}]}


def make(**cfg):
    base = dict(dry_run=True, restart_enabled=True, strategy_selection=True, allowed_confidence=frozenset({"high", "medium"}), cooldown_seconds=0)
    controller = rc.Controller(rc.ControllerConfig(**{**base, **cfg}), Clock())
    controller.healthy = True
    return controller


CASES = [
    (diag("dependency_unavailable:payment-service", confidence="high"), "restart_payment_service", "restart"),
    (diag("dependency_degraded:payment-service", signals=["dependency failure ratio"], service="payment-service"), "clear_payment_failure", "clear"),
    (diag("dependency_degraded:payment-service", signals=["dependency p95 latency"]), "clear_payment_failure", "clear"),
    (diag("dependency_degraded:payment-service", signals=["dependency failure ratio"]), "clear_payment_failure", "clear"),
    (diag("cpu_saturation:user-service", service="user-service"), "throttle_user_service", "throttle"),
    (diag("memory_pressure:order-service"), "restart_order_service", "restart"),
]


@pytest.mark.parametrize("diagnosis, action, strategy", CASES)
def test_the_winner_becomes_the_proposed_action(diagnosis, action, strategy):
    controller = make()
    allowed, reason, action_id = controller._check_policy(diagnosis)
    assert (allowed, action_id) == (True, action), reason
    proposal = controller._create_proposal(diagnosis, action_id)
    ranking = proposal["strategy"]
    assert ranking["winner"] == strategy and ranking["candidates"][0]["action_id"] == action
    assert ranking["candidates"][0]["rank"] == 1 and len(ranking["candidates"]) >= 2
    assert ranking["weights"] and ranking["calibration"]["version"]


def test_different_faults_get_different_winners_through_the_controller():
    winners = set()
    for diagnosis, _, _ in CASES:
        controller = make()
        _, _, action = controller._check_policy(diagnosis)
        winners.add(action)
    assert {"restart_payment_service", "clear_payment_failure", "throttle_user_service"} <= winners


def test_selection_off_keeps_the_previous_mapping_and_adds_no_ranking():
    controller = make(strategy_selection=False)
    diagnosis = diag("dependency_degraded:payment-service", signals=["dependency failure ratio"])
    _, _, action = controller._check_policy(diagnosis)
    assert action == "clear_payment_failure"
    assert "strategy" not in controller._create_proposal(diagnosis, action)
    assert rc.ControllerConfig().strategy_selection is False and rc.STRATEGY_SELECTION is False


def test_restart_is_not_a_candidate_when_the_agent_is_not_configured():
    controller = make(restart_enabled=False)
    ranking = controller._select_strategy(diag("cpu_saturation:user-service", service="user-service"))["ranking"]
    assert "restart" not in [c["strategy"] for c in ranking["candidates"]]
    assert controller._check_policy(diag("cpu_saturation:user-service", service="user-service"))[2] == "throttle_user_service"


def test_unclassified_diagnoses_fall_back_to_the_original_mapping():
    controller = make()
    allowed, reason, action = controller._check_policy(diag("local_behavior:order-service", confidence="medium"))
    assert action == "clear_order_failure" and allowed


def test_waiting_creates_no_proposal_and_says_why(monkeypatch):
    controller = make()
    monkeypatch.setattr(rc, "rank_strategies", lambda fault, **kw: {
        "ranking_version": "t", "calibration": {"version": "t", "source": "t"}, "fault_class": fault, "inputs": {}, "weights": {},
        "winner": "wait", "candidates": [{"rank": 1, "strategy": "wait", "score": 1.0, "restores_health": True,
                                          "predicted_recovery_seconds": 1.0, "predicted_failed_requests": 0.0,
                                          "predicted_downtime_seconds": 0.0, "risk": 0.0}]})
    assert controller._check_policy(diag("cpu_saturation:user-service", service="user-service")) == (False, "strategy_prefers_waiting", None)


def test_every_other_gate_still_applies_to_the_winner():
    assert make(kill_switch=True)._check_policy(CASES[0][0])[1] == "kill_switch_active"
    controller = make(allowed_confidence=frozenset({"high"}))
    assert controller._check_policy(CASES[1][0])[1] == "confidence_medium_not_in_allowlist"
    controller = make()
    first = controller._check_policy(CASES[0][0])[2]
    controller._create_proposal(CASES[0][0], first)
    assert controller._check_policy(CASES[0][0])[1] == "duplicate_active_proposal"


def test_strategies_endpoints_show_the_catalogue_and_a_preview(monkeypatch):
    controller = make()
    controller._check_policy(CASES[0][0])
    monkeypatch.setattr(rc, "controller", controller)
    client = TestClient(rc.app)
    body = client.get("/strategies").json()
    assert body["selection_enabled"] is True and "order-service" in body["latest"] and set(body["catalogue"]["strategies"]) >= {"clear", "restart", "wait"}
    preview = client.get("/strategies/cpu").json()
    assert preview["winner"] == "throttle" and preview["fault_class"] == "cpu"
    assert client.get("/strategies/crash?self_clears_in_seconds=1").json()["winner"] == "wait"
    assert client.get("/strategies/nonsense").status_code == 404


def test_the_incident_record_keeps_the_ranking_bounded():
    controller = make()
    diagnosis = CASES[0][0]
    proposal = controller._create_proposal(diagnosis, controller._check_policy(diagnosis)[2])
    recorded = clean_action(proposal)["strategy"]
    assert recorded["winner"] == "restart" and recorded["candidates"][0]["action_id"] == "restart_payment_service"
    assert set(recorded["candidates"][0]) == {"rank", "strategy", "action_id", "score", "restores_health", "predicted_recovery_seconds", "predicted_failed_requests"}
    assert clean_action({**proposal, "strategy": None})["strategy"] is None


# ------------------------------------------------- prediction beside reality
@pytest.mark.asyncio
async def test_a_finished_action_records_the_twins_prediction_beside_the_measurement():
    controller = make(dry_run=False, verify_window_seconds=10, verify_poll_seconds=5)

    async def call_agent(service):
        return True

    async def query(expression):
        return 1.0

    controller.call_agent, controller.query_prometheus = call_agent, query
    diagnosis = CASES[0][0]
    proposal = controller._create_proposal(diagnosis, controller._check_policy(diagnosis)[2])
    controller.approve(proposal["proposal_id"])
    await controller.execute(proposal["proposal_id"])
    prediction = proposal["prediction"]
    assert proposal["status"] == "succeeded" and prediction["strategy"] == "restart" and prediction["restored"] is True
    assert prediction["predicted_recovery_seconds"] == 1.0 and prediction["measured_seconds"] == 5.0
    assert prediction["error_seconds"] == 4.0 and prediction["calibration"]
    assert clean_action(proposal)["prediction"]["error_seconds"] == 4.0
    await controller.close()


@pytest.mark.asyncio
async def test_no_ranking_means_no_prediction():
    controller = make(dry_run=False, strategy_selection=False, verify_window_seconds=10, verify_poll_seconds=5)

    async def call_agent(service):
        return True

    async def query(expression):
        return 1.0

    controller.call_agent, controller.query_prometheus = call_agent, query
    proposal = controller._create_proposal(CASES[0][0], "restart_payment_service")
    controller.approve(proposal["proposal_id"])
    await controller.execute(proposal["proposal_id"])
    assert "prediction" not in proposal and clean_action(proposal)["prediction"] is None
    await controller.close()
