"""Slice 6.0 seams: explicit config and an injected virtual clock."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from services.anomaly_detector import main as det
from services.recovery_controller import main as rc
from services.root_cause_analyzer import main as rca

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class VirtualClock:
    def __init__(self):
        self.t = T0
        self.sleeps = []

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += timedelta(seconds=seconds)


def test_compute_checks_is_pure_and_uses_config():
    signals = {
        "up": {"user-service": 1, "order-service": 1, "payment-service": 1},
        "errors": {"order-service": 1},
        "totals": {"order-service": 4},
        "latencies": {},
        "dependencies": {},
    }
    loose = det.compute_checks(signals, det.DetectorConfig())
    strict = det.compute_checks(signals, det.DetectorConfig(error_ratio_threshold=0.5))
    assert loose["order-service"]["elevated_error_rate"][0] is True
    assert strict["order-service"]["elevated_error_rate"][0] is False


@pytest.mark.asyncio
async def test_detector_debounce_uses_injected_clock_and_config():
    clock = VirtualClock()
    detector = det.Detector(det.DetectorConfig(alert_for_seconds=20, recovery_for_seconds=30), clock)
    firing = {"order-service": {"dependency_failures": (True, "x")}}
    clear = {"order-service": {"dependency_failures": (False, "x")}}
    detector.update_states(firing)
    assert detector.active() == []
    clock.t += timedelta(seconds=20)
    detector.update_states(firing)
    assert [a["id"] for a in detector.active()] == ["order-service:dependency_failures"]
    detector.update_states(clear)
    clock.t += timedelta(seconds=30)
    detector.update_states(clear)
    assert detector.active() == []
    await detector.close()


@pytest.mark.asyncio
async def test_analyzer_observed_at_comes_from_injected_clock():
    clock = VirtualClock()
    analyzer = rca.Analyzer(rca.AnalyzerConfig(window="5m"), clock)
    sig = {"up": {}, "dependency_totals": {}, "dependency_failures": {}, "dependency_p95": {}}
    diagnosis = analyzer.make_diagnosis("order-service", [{"id": "a", "rule": "elevated_latency"}], sig)
    assert diagnosis["updated_at"] == "2026-12-01T00:00:00Z"
    assert "5m" in diagnosis["missing_evidence"][0]
    await analyzer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("observed,expected", [(0.5, "failed"), (None, "unknown")])
async def test_controller_verification_runs_on_virtual_sleep(observed, expected):
    clock = VirtualClock()
    cfg = rc.ControllerConfig(dry_run=False, verify_window_seconds=20, verify_poll_seconds=5)
    controller = rc.Controller(cfg, clock)
    diagnosis = {
        "service": "order-service",
        "status": "diagnosed",
        "related_anomaly_ids": [],
        "hypotheses": [{"cause": "payment-service is unavailable", "confidence": "high"}],
    }

    async def read():
        return {"analyzer_status": "healthy", "active_diagnoses": [diagnosis]}

    async def call(*_):
        return True

    async def query(expression):
        if observed is not None and expression.startswith("up{"):
            return 1.0
        return observed

    controller.read_diagnoses, controller.call_action, controller.query_prometheus = read, call, query
    await controller.evaluate()
    pid = next(iter(controller.proposals))
    controller.approve(pid)
    started = asyncio.get_running_loop().time()
    await controller.execute(pid)
    assert asyncio.get_running_loop().time() - started < 1  # no real waiting
    assert clock.sleeps == [5, 5, 5, 5]
    assert controller.proposals[pid]["status"] == expected
    await controller.close()


def test_kill_switch_and_dry_run_come_from_explicit_config():
    controller = rc.Controller(rc.ControllerConfig(kill_switch=True))
    controller.healthy = True
    diagnosis = {"service": "s", "status": "diagnosed", "hypotheses": [{"cause": "payment-service is unavailable", "confidence": "high"}]}
    assert controller._check_policy(diagnosis)[1] == "kill_switch_active"
    asyncio.run(controller.close())
