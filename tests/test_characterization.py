"""Characterization (golden) tests for the detector, analyzer and controller.

These pin the CURRENT observable behaviour so the slice 6.0 refactor can be
shown to be behaviour-preserving. Outputs are compared with JSON files in
tests/golden/. Regenerate deliberately with: UPDATE_GOLDEN=1 python -m pytest
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services.anomaly_detector import main as detector_main
from services.recovery_controller import main as rc_main
from services.root_cause_analyzer import main as rca_main

GOLDEN = Path(__file__).parent / "golden"
T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def check_golden(name: str, value) -> None:
    path = GOLDEN / f"{name}.json"
    text = json.dumps(value, indent=2, sort_keys=True, default=str) + "\n"
    if os.environ.get("UPDATE_GOLDEN"):
        path.write_text(text)
    assert path.exists(), f"missing golden file {path}; run with UPDATE_GOLDEN=1"
    assert path.read_text() == text


def vec(value, **labels):
    return {"metric": labels, "value": [0, str(value)]}


# ---------------------------------------------------------------- detector
DETECTOR_CASES = {
    "all_clear": dict(up=(1, 1, 1), errors={}, totals={"order-service": 10}, latency={}, deps=0),
    "target_down_and_missing": dict(up=(1, 0, None), errors={}, totals={}, latency={}, deps=0),
    "error_ratio_boundary": dict(
        up=(1, 1, 1), errors={"order-service": 1}, totals={"order-service": 4}, latency={}, deps=0
    ),
    "error_below_min_requests": dict(
        up=(1, 1, 1), errors={"order-service": 2}, totals={"order-service": 2}, latency={}, deps=0
    ),
    "latency_and_deps": dict(
        up=(1, 1, 1),
        errors={},
        totals={"payment-service": 5},
        latency={"payment-service": 1.0, "user-service": 0.99},
        deps=2,
    ),
}


def detector_responses(case):
    up = []
    for job, value in zip(("user-service", "order-service", "payment-service"), case["up"]):
        if value is not None:
            up.append(vec(value, job=job))
    errors = [vec(v, service=k) for k, v in case["errors"].items()]
    latency = [vec(v, service=k) for k, v in case["latency"].items()]
    deps = [vec(case["deps"], service="order-service")] if case["deps"] else []
    return iter(
        [
            up,
            errors,
            [vec(v, service=k) for k, v in case["totals"].items()],
            latency,
            deps,
            # recent-window (30s) signals mirror the 2m ones: still happening
            errors,
            latency,
            deps,
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case_name", sorted(DETECTOR_CASES))
async def test_detector_checks_are_stable(monkeypatch, case_name):
    monkeypatch.setattr(detector_main, "now", lambda: T0)
    monkeypatch.setattr(detector_main, "ALERT_FOR_SECONDS", 0)
    detector = detector_main.Detector()
    responses = detector_responses(DETECTOR_CASES[case_name])
    queries = []

    async def fake_query(expression):
        queries.append(expression)
        return next(responses)

    monkeypatch.setattr(detector, "query", fake_query)
    try:
        await detector.evaluate()
        result = {
            "active": sorted(detector.active(), key=lambda a: a["id"]),
            "queries": queries,
        }
    finally:
        await detector.close()
    check_golden(f"detector_{case_name}", result)


# ---------------------------------------------------------------- analyzer
def signals(up=(1, 1, 1), totals=None, failures=None, p95=None):
    return {
        "up": {
            k: v
            for k, v in zip(("user-service", "order-service", "payment-service"), up)
            if v is not None
        },
        "dependency_totals": totals or {},
        "dependency_failures": failures or {},
        "dependency_p95": p95 or {},
    }


def anomaly(service, rule):
    return {"id": f"{service}:{rule}", "service": service, "rule": rule}


ANALYZER_CASES = {
    "payment_degraded_medium": (
        "order-service",
        [anomaly("order-service", "dependency_failures")],
        signals(totals={"user-service": 10, "payment-service": 10}, failures={"payment-service": 8}),
    ),
    "payment_down_high": (
        "order-service",
        [anomaly("order-service", "dependency_failures")],
        signals(up=(1, 1, 0), totals={"user-service": 10, "payment-service": 10}, failures={"payment-service": 10}),
    ),
    "slow_dependency": (
        "order-service",
        [anomaly("order-service", "elevated_latency")],
        signals(totals={"user-service": 10, "payment-service": 10}, p95={"payment-service": 3.0}),
    ),
    "no_traffic": (
        "order-service",
        [anomaly("order-service", "dependency_failures")],
        signals(),
    ),
    "order_local_low": (
        "order-service",
        [anomaly("order-service", "elevated_error_rate")],
        signals(totals={"user-service": 10, "payment-service": 10}),
    ),
    "order_unlocalized": (
        "order-service",
        [anomaly("order-service", "elevated_error_rate")],
        signals(totals={"user-service": 1}),
    ),
    "user_service_target_down": (
        "user-service",
        [anomaly("user-service", "target_unavailable")],
        signals(up=(0, 1, 1), totals={"user-service": 10, "payment-service": 10}),
    ),
    "multiple_targets_down": (
        "order-service",
        [anomaly("order-service", "target_unavailable")],
        signals(up=(0, 1, 0), totals={"user-service": 10, "payment-service": 10}, failures={"user-service": 10, "payment-service": 10}),
    ),
}


@pytest.mark.parametrize("case_name", sorted(ANALYZER_CASES))
def test_analyzer_diagnosis_is_stable(monkeypatch, case_name):
    import asyncio

    monkeypatch.setattr(rca_main, "now", lambda: T0)
    analyzer = rca_main.Analyzer()
    try:
        service, anomalies, sig = ANALYZER_CASES[case_name]
        diagnosis = analyzer.make_diagnosis(service, anomalies, sig)
    finally:
        asyncio.run(analyzer.close())
    check_golden(f"analyzer_{case_name}", diagnosis)


# -------------------------------------------------------------- controller
def diag(cause="payment-service is unavailable", confidence="high", status="diagnosed", service="order-service"):
    return {
        "service": service,
        "status": status,
        "related_anomaly_ids": [f"{service}:dependency_failures"],
        "hypotheses": [{"rank": 1, "cause": cause, "confidence": confidence}],
    }


POLICY_CASES = {
    "allowed_payment": diag(),
    "allowed_user": diag(cause="user-service is unavailable"),
    "medium_denied": diag(confidence="medium"),
    "insufficient": diag(status="insufficient_evidence", cause="insufficient evidence", confidence="low"),
    "unmapped_cause": diag(cause="multiple service targets unavailable"),
    "no_hypotheses": {"service": "order-service", "status": "diagnosed", "hypotheses": []},
}


@pytest.fixture
def ids(monkeypatch):
    counter = iter(range(1, 1000))
    monkeypatch.setattr(rc_main, "new_id", lambda: f"id{next(counter):04d}")
    monkeypatch.setattr(rc_main, "now", lambda: T0)


def test_controller_policy_decisions_are_stable(monkeypatch, ids):
    import asyncio

    monkeypatch.setattr(rc_main, "ALLOWED_CONFIDENCE", {"high"})
    monkeypatch.setattr(rc_main, "KILL_SWITCH", False)
    controller = rc_main.Controller()
    controller.healthy = True
    decisions = {name: list(controller._check_policy(d)) for name, d in sorted(POLICY_CASES.items())}
    controller.healthy = False
    decisions["unhealthy_inputs"] = list(controller._check_policy(POLICY_CASES["allowed_payment"]))
    controller.healthy = True
    monkeypatch.setattr(rc_main, "KILL_SWITCH", True)
    decisions["kill_switch"] = list(controller._check_policy(POLICY_CASES["allowed_payment"]))
    monkeypatch.setattr(rc_main, "KILL_SWITCH", False)
    controller.cooldowns["clear_payment_failure"] = T0 - timedelta(seconds=100)
    monkeypatch.setattr(rc_main, "COOLDOWN_SECONDS", 300)
    decisions["cooldown"] = list(controller._check_policy(POLICY_CASES["allowed_payment"]))
    asyncio.run(controller.close())
    check_golden("controller_policy", decisions)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["succeeded", "unknown", "call_failed", "verification_failed"])
async def test_controller_lifecycle_is_stable(monkeypatch, ids, outcome):
    monkeypatch.setattr(rc_main, "DRY_RUN", False)
    monkeypatch.setattr(rc_main, "KILL_SWITCH", False)
    monkeypatch.setattr(rc_main, "ALLOWED_CONFIDENCE", {"high"})
    monkeypatch.setattr(rc_main, "VERIFY_WINDOW_SECONDS", 10)
    monkeypatch.setattr(rc_main, "VERIFY_POLL_SECONDS", 0)
    # A clock that advances 1s per call so the verify loop terminates.
    state = {"t": T0}

    def ticking_now():
        state["t"] = state["t"] + timedelta(seconds=1)
        return state["t"]

    monkeypatch.setattr(rc_main, "now", ticking_now)
    controller = rc_main.Controller()
    calls = []

    async def fake_read():
        return {"analyzer_status": "healthy", "active_diagnoses": [diag()]}

    async def fake_call(target, endpoint, payload):
        calls.append([target, endpoint, payload])
        return outcome != "call_failed"

    async def fake_query(expression):
        # unknown: nothing can be observed; verification_failed: the 5xx ratio stays high.
        if outcome == "unknown":
            return None
        if expression.startswith("up{"):
            return 1.0
        return {"succeeded": 0.0, "verification_failed": 0.5}[outcome]

    monkeypatch.setattr(controller, "read_diagnoses", fake_read)
    monkeypatch.setattr(controller, "call_action", fake_call)
    monkeypatch.setattr(controller, "query_prometheus", fake_query)
    try:
        await controller.evaluate()
        proposal_id = next(iter(controller.proposals))
        controller.approve(proposal_id)
        await controller.execute(proposal_id)
        result = {
            "proposals": list(controller.proposals.values()),
            "audit": list(controller.audit),
            "calls": calls,
            "cooldowns": {k: v.isoformat() for k, v in controller.cooldowns.items()},
        }
    finally:
        await controller.close()
    check_golden(f"controller_lifecycle_{outcome}", result)


@pytest.mark.asyncio
async def test_controller_dry_run_repeats_are_pinned(monkeypatch, ids):
    """Dry-run repeats collapse to one proposal per incident (F1, fixed in slice 6.5)."""
    monkeypatch.setattr(rc_main, "DRY_RUN", True)
    monkeypatch.setattr(rc_main, "ALLOWED_CONFIDENCE", {"high"})
    controller = rc_main.Controller()

    async def fake_read():
        return {"analyzer_status": "healthy", "active_diagnoses": [diag()]}

    monkeypatch.setattr(controller, "read_diagnoses", fake_read)
    try:
        for _ in range(3):
            await controller.evaluate()
        result = {"count": len(controller.proposals), "statuses": sorted(p["status"] for p in controller.proposals.values())}
    finally:
        await controller.close()
    check_golden("controller_dry_run_repeats", result)
