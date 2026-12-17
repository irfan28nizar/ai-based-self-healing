"""Slice 6.5: regression tests for each Phase 5 defect fixed via the twin."""
import asyncio

import pytest

from services.recovery_controller import main as rc
from simulator.harness import run_scenario
from simulator.scenario import FaultEvent, Scenario
from tests.conftest import ADMIN_HEADERS


def diag(cause="payment-service is unavailable", confidence="high"):
    return {
        "service": "order-service",
        "status": "diagnosed",
        "related_anomaly_ids": ["order-service:dependency_failures"],
        "hypotheses": [{"cause": cause, "confidence": confidence}],
    }


# ------------------------------------------------------------------- F1
@pytest.mark.asyncio
async def test_f1_dry_run_creates_one_proposal_per_incident():
    controller = rc.Controller(rc.ControllerConfig(dry_run=True))
    payload = {"analyzer_status": "healthy", "active_diagnoses": [diag()]}

    async def read():
        return payload

    controller.read_diagnoses = read
    for _ in range(10):
        await controller.evaluate()
    assert len(controller.proposals) == 1
    assert next(iter(controller.proposals.values()))["status"] == "dry_run"
    await controller.close()


def test_f1_second_incident_gets_a_second_dry_run_proposal():
    scenario = Scenario(
        name="two_incidents",
        duration_seconds=900,
        faults=(
            FaultEvent(60, "payment", "target_down"),
            FaultEvent(250, "payment", "target_up"),
            FaultEvent(520, "payment", "target_down"),
        ),
        controller={"dry_run": True},
    )
    result = run_scenario(scenario)
    statuses = [p["status"] for p in result["final"]["proposals"]]
    assert statuses == ["dry_run_resolved", "dry_run"]


@pytest.mark.asyncio
async def test_f1_proposal_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(rc, "PROPOSAL_RETENTION", 5)
    controller = rc.Controller(rc.ControllerConfig(dry_run=False))
    for i in range(12):
        controller.proposals[f"p{i}"] = {"proposal_id": f"p{i}", "status": "failed", "action_id": "a", "service": "s"}
    controller.proposals["live"] = {"proposal_id": "live", "status": "pending", "action_id": "a", "service": "s", "expires_at": None}

    async def read():
        return {"analyzer_status": "healthy", "active_diagnoses": []}

    controller.read_diagnoses = read
    await controller.evaluate()
    assert len(controller.proposals) == 5
    assert "live" in controller.proposals  # active proposals are never pruned
    await controller.close()


# ------------------------------------------------------------------- F2
@pytest.mark.asyncio
async def test_f2_unapproved_pending_proposal_expires_and_unblocks_the_action():
    from datetime import datetime, timedelta, timezone

    clock_now = {"t": datetime(2026, 12, 1, tzinfo=timezone.utc)}

    class Clock:
        def now(self):
            return clock_now["t"]

        async def sleep(self, seconds):
            clock_now["t"] += timedelta(seconds=seconds)

    controller = rc.Controller(rc.ControllerConfig(dry_run=False, approval_expiry_seconds=120), Clock())

    async def read():
        return {"analyzer_status": "healthy", "active_diagnoses": [diag()]}

    controller.read_diagnoses = read
    await controller.evaluate()
    first = next(iter(controller.proposals.values()))
    assert first["status"] == "pending"
    clock_now["t"] += timedelta(seconds=121)
    await controller.evaluate()  # sweep expires it
    assert first["status"] == "expired"
    assert any(r["event"] == "expired" and "without approval" in r["detail"] for r in controller.audit)
    await controller.evaluate()  # the action is no longer blocked
    statuses = [p["status"] for p in controller.proposals.values()]
    assert statuses == ["expired", "pending"]
    with pytest.raises(ValueError):
        controller.approve(first["proposal_id"])
    await controller.close()


# ------------------------------------------------------------------- F5
def _healthy_controller(**config):
    controller = rc.Controller(rc.ControllerConfig(dry_run=False, **config))
    controller.healthy = True
    return controller


def _pending(controller):
    controller.proposals["p1"] = {
        "proposal_id": "p1", "service": "order-service", "action_id": "clear_payment_failure",
        "target_service": "payment-service", "status": "pending", "dry_run": False,
        "created_at": "2026-12-01T00:00:00Z", "expires_at": "2999-01-01T00:00:00Z",
        "approved_at": None, "started_at": None, "completed_at": None, "result": None,
        "verification_evidence": None,
    }


def test_f5_set_kill_switch_blocks_new_proposals_at_runtime():
    controller = _healthy_controller()
    assert controller._check_policy(diag())[0] is True
    controller.set_kill_switch(True)
    assert controller._check_policy(diag()) == (False, "kill_switch_active", None)
    controller.set_kill_switch(False)
    assert controller._check_policy(diag())[0] is True
    events = [r for r in controller.audit if r["event"] == "kill_switch_changed"]
    assert [r["detail"] for r in events] == ["kill_switch False -> True", "kill_switch True -> False"]
    asyncio.run(controller.close())


def test_f5_kill_switch_blocks_approval():
    controller = _healthy_controller()
    _pending(controller)
    controller.set_kill_switch(True)
    with pytest.raises(ValueError, match="kill_switch_active"):
        controller.approve("p1")
    assert controller.proposals["p1"]["status"] == "pending"
    asyncio.run(controller.close())


@pytest.mark.asyncio
async def test_f5_kill_switch_between_approval_and_execution_prevents_the_action():
    controller = _healthy_controller()
    _pending(controller)
    calls = []

    async def call(*args):
        calls.append(args)
        return True

    controller.call_action = call
    controller.approve("p1")
    controller.set_kill_switch(True)
    await controller.execute("p1")
    assert calls == []
    assert controller.proposals["p1"]["status"] == "denied"
    await controller.close()


@pytest.mark.asyncio
async def test_f5_kill_switch_endpoint_changes_state_without_restart(monkeypatch):
    import httpx

    fresh = rc.Controller(rc.ControllerConfig(dry_run=False))
    monkeypatch.setattr(rc, "controller", fresh)
    transport = httpx.ASGITransport(app=rc.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/kill-switch")).json() == {"kill_switch": False}
        assert (await client.post("/kill-switch", json={"enabled": True}, headers=ADMIN_HEADERS)).json() == {"kill_switch": True}
        assert (await client.get("/proposals")).json()["kill_switch"] is True
        assert (await client.post("/kill-switch", json={"enabled": "nope"}, headers=ADMIN_HEADERS)).status_code == 422
    await fresh.close()


# ------------------------------------------------------------------- F6
def _signals(**overrides):
    base = {
        "up": {"user-service": 1, "order-service": 1, "payment-service": 1},
        "dependency_totals": {"user-service": 10, "payment-service": 10},
        "dependency_failures": {"payment-service": 10},
        "dependency_p95": {},
    }
    base.update(overrides)
    return base


def _diagnose(service, anomaly_rule):
    from services.root_cause_analyzer import main as rca

    analyzer = rca.Analyzer(rca.AnalyzerConfig())
    try:
        return analyzer.make_diagnosis(service, [{"id": f"{service}:{anomaly_rule}", "rule": anomaly_rule}], _signals())
    finally:
        asyncio.run(analyzer.close())


def test_f6_leaf_service_diagnosis_is_not_led_by_another_services_cause():
    diagnosis = _diagnose("user-service", "elevated_error_rate")
    causes = [h["cause"] for h in diagnosis["hypotheses"]]
    assert not any(c.startswith("payment-service") for c in causes)
    assert diagnosis["status"] == "insufficient_evidence"
    assert not any("payment-service" in note for note in diagnosis["missing_evidence"])


def test_f6_leaf_service_still_sees_its_own_dependency_evidence():
    diagnosis = _diagnose("payment-service", "elevated_error_rate")
    assert diagnosis["hypotheses"][0]["cause"] == "payment-service is failing or degraded"
    assert all(e["dependency"] in ("payment-service", "none") for e in diagnosis["hypotheses"][0]["evidence"])


def test_f6_order_service_still_considers_both_dependencies():
    diagnosis = _diagnose("order-service", "dependency_failures")
    assert diagnosis["hypotheses"][0]["cause"] == "payment-service is failing or degraded"
    assert diagnosis["status"] == "diagnosed"


# ------------------------------------------------------------------- F7
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "readings,expected",
    [
        ([0.5, 0.5, 0.5], "failed"),  # 5xx ratio stays high for the whole window
        ([None, None, None], "unknown"),  # never observable
        ([None, 0.5, None], "failed"),  # observed false at least once, never true
        ([0.5, 0.0], "succeeded"),
    ],
)
async def test_f7_verification_distinguishes_failed_from_unknown(readings, expected):
    from datetime import datetime, timedelta, timezone

    state = {"t": datetime(2026, 12, 1, tzinfo=timezone.utc)}

    class Clock:
        def now(self):
            return state["t"]

        async def sleep(self, seconds):
            state["t"] += timedelta(seconds=seconds)

    controller = rc.Controller(rc.ControllerConfig(dry_run=False, verify_window_seconds=15, verify_poll_seconds=5), Clock())
    controller.healthy = True
    values = iter(readings)

    async def call(*_):
        return True

    async def query(expression):
        if expression.startswith("up{"):
            return 1.0
        return next(values, None)

    controller.call_action, controller.query_prometheus = call, query
    proposal = controller._create_proposal(diag(), "clear_payment_failure")
    controller.approve(proposal["proposal_id"])
    await controller.execute(proposal["proposal_id"])
    assert proposal["status"] == expected and proposal["result"] == expected
    assert any(r["event"] == expected for r in controller.audit)
    await controller.close()


# ------------------------------------------------------------------- F8
@pytest.mark.asyncio
async def test_f8_approved_execution_task_is_retained_until_finished_and_cancelled_on_close(monkeypatch):
    import httpx

    controller = rc.Controller(rc.ControllerConfig(dry_run=False))
    monkeypatch.setattr(rc, "controller", controller)
    _pending(controller)
    release = asyncio.Event()

    async def slow_execute(proposal_id):
        await release.wait()

    controller.execute = slow_execute
    transport = httpx.ASGITransport(app=rc.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/proposals/p1/approve", headers=ADMIN_HEADERS)).status_code == 200
        assert len(controller._tasks) == 1  # held by the controller, not just the loop
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert controller._tasks == set()

    blocked = asyncio.Event()

    async def never(proposal_id):
        await blocked.wait()

    task = controller.spawn(never("x"))
    await asyncio.sleep(0)
    await controller.close()  # shutdown cancels what is still running
    assert task.cancelled() and controller._tasks == set()


@pytest.mark.asyncio
async def test_f8_background_failure_is_logged_not_swallowed(caplog):
    controller = rc.Controller(rc.ControllerConfig())

    async def boom():
        raise RuntimeError("execution blew up")

    with caplog.at_level("ERROR"):
        controller.spawn(boom())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert any("Background task failed" in r.message for r in caplog.records)
    assert controller._tasks == set()
    await controller.close()
