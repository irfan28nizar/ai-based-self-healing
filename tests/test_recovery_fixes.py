"""Slice 6.5: regression tests for each Phase 5 defect fixed via the twin."""
import asyncio

import pytest

from services.recovery_controller import main as rc
from simulator.harness import run_scenario
from simulator.scenario import FaultEvent, Scenario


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
