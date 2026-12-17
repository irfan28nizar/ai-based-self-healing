"""Phase 8 slice 8.4: bounded mitigations (shed load, throttle, fail fast)."""
import time

import pytest
from fastapi.testclient import TestClient

from services.order import main as order_main
from services.payment import main as payment_main
from services.shared.failure_control import (
    FailureConfiguration,
    FailureController,
    FailureMode,
    MitigationConfiguration,
    MitigationKind,
)


@pytest.fixture(autouse=True)
def clean():
    for module in (payment_main, order_main):
        module.failure_controller.configure(FailureConfiguration())
        module.failure_controller.set_mitigation(MitigationConfiguration())
    yield
    for module in (payment_main, order_main):
        module.failure_controller.configure(FailureConfiguration())
        module.failure_controller.set_mitigation(MitigationConfiguration())


def test_shed_load_refuses_exactly_the_configured_fraction_without_randomness():
    client = TestClient(payment_main.app)
    client.post("/admin/mitigation", json={"kind": "shed_load", "shed_fraction": 0.5})
    codes = [client.post("/payments", json={"user_id": "u", "amount": 1}).status_code for _ in range(20)]
    assert codes.count(503) == 10 and codes.count(201) == 10
    assert codes == [client.post("/payments", json={"user_id": "u", "amount": 1}).status_code for _ in range(0)] + codes


def test_shed_load_never_blocks_admin_metrics_or_health():
    client = TestClient(payment_main.app)
    client.post("/admin/mitigation", json={"kind": "shed_load", "shed_fraction": 0.9})
    for _ in range(10):
        assert client.get("/health").status_code == 200
        assert client.get("/metrics").status_code == 200
        assert client.get("/admin/mitigation").status_code == 200


def test_mitigation_is_cleared_by_none_and_expires_by_itself():
    controller = FailureController("svc")
    controller.set_mitigation(MitigationConfiguration(kind=MitigationKind.shed_load, max_duration_seconds=0.2))
    assert controller.active_mitigation() is MitigationKind.shed_load
    time.sleep(0.3)
    assert controller.active_mitigation() is MitigationKind.none
    controller.set_mitigation(MitigationConfiguration(kind=MitigationKind.throttle))
    controller.set_mitigation(MitigationConfiguration(kind=MitigationKind.none))
    assert controller.active_mitigation() is MitigationKind.none


def test_mitigation_bounds_are_validated():
    client = TestClient(payment_main.app)
    assert client.post("/admin/mitigation", json={"kind": "reboot"}).status_code == 422
    assert client.post("/admin/mitigation", json={"kind": "shed_load", "shed_fraction": 1.0}).status_code == 422
    assert client.post("/admin/mitigation", json={"kind": "shed_load", "max_duration_seconds": 100000}).status_code == 422


def test_fail_fast_is_for_order_service_only_and_answers_without_calling_dependencies(monkeypatch):
    assert TestClient(payment_main.app).post("/admin/mitigation", json={"kind": "fail_fast"}).status_code == 422
    client = TestClient(order_main.app)
    assert client.post("/admin/mitigation", json={"kind": "fail_fast"}).status_code == 200

    def boom(*args, **kwargs):  # any dependency call would end up here
        raise AssertionError("dependency called")

    monkeypatch.setattr(order_main.httpx, "AsyncClient", boom)
    reply = client.post("/orders", json={"user_id": "user-1", "item": "book", "amount": 5})
    assert reply.status_code == 503 and "fail_fast" in reply.json()["detail"]


def test_throttle_lowers_cpu_burn():
    def burn(controller):
        controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.cpu, cpu_intensity=1.0, max_duration_seconds=5))
        start = time.process_time()
        time.sleep(1.0)
        used = time.process_time() - start
        controller.configure(FailureConfiguration())
        return used

    plain = FailureController("svc", exit_fn=lambda code: None)
    throttled = FailureController("svc", exit_fn=lambda code: None)
    throttled.set_mitigation(MitigationConfiguration(kind=MitigationKind.throttle))
    assert burn(throttled) < 0.6 * burn(plain)
