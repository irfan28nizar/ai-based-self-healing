"""Slice 7.6: incident-scoped safety limits (hold after failed verification, proposal cap)."""
from datetime import datetime, timedelta, timezone

import pytest

from fastapi.testclient import TestClient

from services.recovery_controller import main as rc
from tests.conftest import ADMIN_HEADERS

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
ACTION = "clear_payment_failure"


class Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def diag(cause="payment-service is unavailable", confidence="high"):
    return {"service": "order-service", "status": "diagnosed", "related_anomaly_ids": ["x"],
            "hypotheses": [{"cause": cause, "confidence": confidence}]}


def make(**cfg):
    clock = Clock()
    base = dict(dry_run=False, verify_window_seconds=10, verify_poll_seconds=5, cooldown_seconds=0)
    controller = rc.Controller(rc.ControllerConfig(**{**base, **cfg}), clock)
    controller.healthy = True
    return controller, clock


async def run_action(controller, ratio):
    async def call(*_):
        return True

    async def query(expression):
        return 1.0 if expression.startswith("up{") else ratio

    controller.call_action, controller.query_prometheus = call, query
    proposal = controller._create_proposal(diag(), ACTION)
    controller.approve(proposal["proposal_id"])
    await controller.execute(proposal["proposal_id"])
    return proposal


@pytest.mark.asyncio
async def test_failed_verification_holds_the_action_and_audits_it():
    controller, _ = make()
    proposal = await run_action(controller, 0.5)
    assert proposal["status"] == "failed"
    held = controller.holds()["holds"]
    assert [h["action_id"] for h in held] == [ACTION] and held[0]["held_since"]
    assert any(r["event"] == "hold_set" and r["proposal_id"] == proposal["proposal_id"] for r in controller.audit)
    assert controller._check_policy(diag())[:2] == (False, "action_held_after_failed_verification")
    await controller.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio, status", [(0.0, "succeeded"), (None, "unknown")])
async def test_succeeded_or_unknown_verification_does_not_hold(ratio, status):
    controller, _ = make()
    proposal = await run_action(controller, ratio)
    assert proposal["status"] == status
    assert controller.holds()["holds"] == []
    await controller.close()


@pytest.mark.asyncio
async def test_cooldown_is_still_reported_first_and_the_hold_remains_after_it():
    controller, clock = make(cooldown_seconds=100)
    await run_action(controller, 0.5)
    assert controller._check_policy(diag())[1].startswith("cooldown_")
    clock.t += timedelta(seconds=101)
    assert controller._check_policy(diag())[1] == "action_held_after_failed_verification"
    await controller.close()


@pytest.mark.asyncio
async def test_release_clears_the_hold_keeps_the_cap_and_is_audited():
    controller, _ = make(max_proposals_per_incident=2)
    await run_action(controller, 0.5)                     # proposal 1 of 2, held
    assert controller._check_policy(diag())[0] is False
    result = controller.release_hold(ACTION, "Asha N.")
    assert result["holds"] == []
    assert controller._check_policy(diag())[0] is True     # 1 of 2 used, hold gone
    controller._create_proposal(diag(), ACTION).update(status="failed")  # 2 of 2
    assert controller._check_policy(diag())[1] == "incident_proposal_limit_reached"  # the cap survives a release
    released = [r for r in controller.audit if r["event"] == "hold_released"]
    assert released and "released_by=Asha N." in released[0]["detail"]
    await controller.close()


def test_release_errors():
    controller, _ = make()
    with pytest.raises(KeyError):
        controller.release_hold(ACTION)
    controller._incident_state(ACTION)["held_since"] = "x"
    with pytest.raises(ValueError, match="invalid_approver"):
        controller.release_hold(ACTION, "a@b.com")
    assert controller.holds()["holds"]  # a rejected release changes nothing


def test_proposals_are_capped_per_action_per_incident():
    controller, _ = make(max_proposals_per_incident=3)
    for n in range(3):
        assert controller._check_policy(diag())[0] is True
        controller._create_proposal(diag(), ACTION).update(status="expired")
    assert controller._check_policy(diag())[1] == "incident_proposal_limit_reached"
    # Another action has its own count.
    assert controller._check_policy(diag("user-service is unavailable"))[0] is True


@pytest.mark.asyncio
async def test_a_quiet_period_ends_the_incident_and_resets_the_count_and_clears_a_hold():
    controller, clock = make(incident_quiet_seconds=120, max_proposals_per_incident=1)
    await run_action(controller, 0.5)
    assert controller._check_policy(diag())[0] is False
    controller._track_incidents([diag()], clock.now())            # still implicated: nothing ends
    clock.t += timedelta(seconds=300)
    controller._track_incidents([diag()], clock.now())
    assert controller.holds()["holds"]
    controller._track_incidents([], clock.now())                  # first quiet evaluation starts the clock
    assert controller.holds()["holds"]
    clock.t += timedelta(seconds=119)
    controller._track_incidents([], clock.now())
    assert controller.holds()["holds"]
    clock.t += timedelta(seconds=2)
    controller._track_incidents([], clock.now())
    assert controller.holds()["holds"] == [] and controller.holds()["incidents"] == {}
    assert controller._check_policy(diag())[0] is True
    assert any(r["event"] == "hold_cleared_incident_ended" for r in controller.audit)
    await controller.close()


@pytest.mark.asyncio
async def test_an_incident_state_made_without_evaluation_still_expires():
    controller, clock = make(incident_quiet_seconds=10)
    controller._create_proposal(diag(), ACTION)
    assert controller._incidents[ACTION]["last_implied"] is None  # no clock read at creation
    controller._track_incidents([], clock.now())
    clock.t += timedelta(seconds=11)
    controller._track_incidents([], clock.now())
    assert controller._incidents == {}
    await controller.close()


@pytest.mark.asyncio
async def test_evaluate_applies_the_cap_end_to_end():
    controller, clock = make(approval_expiry_seconds=20, evaluation_interval=15, max_proposals_per_incident=2)
    payload = {"analyzer_status": "healthy", "active_diagnoses": [diag()]}

    async def read():
        return payload

    controller.read_diagnoses = read
    for _ in range(12):
        await controller.evaluate()
        clock.t += timedelta(seconds=15)
    assert len(controller.proposals) == 2
    assert [d["detail"] for d in controller.decisions if d["outcome"] == "denied"][-1] == "incident_proposal_limit_reached"
    await controller.close()


def test_endpoints_expose_and_release_holds(monkeypatch):
    controller, _ = make()
    monkeypatch.setattr(rc, "controller", controller)
    client = TestClient(rc.app)
    assert client.get("/holds").json()["holds"] == []
    assert client.post(f"/holds/{ACTION}/release", headers=ADMIN_HEADERS).status_code == 404
    controller._incident_state(ACTION)["held_since"] = "2026-12-01T00:00:00Z"
    assert client.post(f"/holds/{ACTION}/release", json={"releaser": "a@b.com"}, headers=ADMIN_HEADERS).status_code == 422
    ok = client.post(f"/holds/{ACTION}/release", json={"releaser": "Asha"}, headers=ADMIN_HEADERS)
    assert ok.status_code == 200 and ok.json()["holds"] == []
    assert client.get("/health").json()["rules_version"] == "controller-rules.3"


def test_defaults_and_environment_settings():
    cfg = rc.ControllerConfig()
    assert (cfg.max_proposals_per_incident, cfg.incident_quiet_seconds) == (3, 120)
    assert rc.RULES_VERSION == "controller-rules.3"
