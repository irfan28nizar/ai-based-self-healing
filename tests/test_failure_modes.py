"""Phase 8 slice 8.1: crash, CPU and memory fault modes (services/shared/failure_control.py)."""
import time

import pytest
from fastapi.testclient import TestClient

from services.payment import main as payment_main
from services.shared.failure_control import (
    FailureConfiguration,
    FailureController,
    FailureMode,
)


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_crash_calls_exit_with_a_failure_code():
    exits = []
    controller = FailureController("svc", exit_fn=exits.append)
    controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.crash))
    assert wait_for(lambda: exits == [1])


def test_disabled_crash_does_not_exit():
    exits = []
    controller = FailureController("svc", exit_fn=exits.append)
    controller.configure(FailureConfiguration(enabled=False, mode=FailureMode.crash))
    time.sleep(0.8)
    assert exits == []


def test_cpu_fault_burns_cpu_and_stops_when_cleared():
    controller = FailureController("svc", exit_fn=lambda code: None)
    start = time.process_time()
    controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.cpu, cpu_intensity=1.0))
    time.sleep(0.6)
    burned = time.process_time() - start
    assert burned > 0.25
    controller.configure(FailureConfiguration(enabled=False))
    time.sleep(0.3)  # let the burner notice
    mark = time.process_time()
    time.sleep(0.5)
    assert time.process_time() - mark < 0.1


def test_memory_fault_grows_to_target_and_frees_on_clear():
    controller = FailureController("svc", exit_fn=lambda code: None)
    controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.memory, memory_mb=20))
    assert wait_for(lambda: controller.memory_held_bytes >= 20 * 1024 * 1024)
    time.sleep(1.2)  # it holds at the target, it does not keep growing
    assert controller.memory_held_bytes == 20 * 1024 * 1024
    controller.configure(FailureConfiguration(enabled=False))
    assert controller.memory_held_bytes == 0


@pytest.mark.parametrize("mode", [FailureMode.cpu, FailureMode.memory])
def test_resource_faults_end_by_themselves(mode):
    controller = FailureController("svc", exit_fn=lambda code: None)
    controller.configure(
        FailureConfiguration(enabled=True, mode=mode, memory_mb=10, max_duration_seconds=0.4)
    )
    assert wait_for(lambda: controller.configuration.enabled is False, timeout=4)
    assert controller.memory_held_bytes == 0


def test_replacing_a_fault_stops_the_old_one():
    controller = FailureController("svc", exit_fn=lambda code: None)
    controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.memory, memory_mb=30))
    assert wait_for(lambda: controller.memory_held_bytes > 0)
    controller.configure(FailureConfiguration(enabled=True, mode=FailureMode.error))
    assert controller.memory_held_bytes == 0
    assert controller.configuration.mode is FailureMode.error


@pytest.fixture
def client(monkeypatch):
    controller = FailureController("payment-service", exit_fn=lambda code: None)
    monkeypatch.setattr(payment_main, "failure_controller", controller)
    yield TestClient(payment_main.app), controller
    controller.configure(FailureConfiguration(enabled=False))


@pytest.mark.parametrize("mode", ["cpu", "memory"])
def test_service_keeps_answering_during_resource_faults(client, mode):
    http, controller = client
    reply = http.post("/admin/failure", json={"enabled": True, "mode": mode, "memory_mb": 10})
    assert reply.status_code == 200
    assert http.get("/health").status_code == 200
    assert http.post("/payments", json={"user_id": "user-1", "amount": 5}).status_code == 201


def test_crash_through_the_endpoint_calls_exit(monkeypatch):
    exits = []
    controller = FailureController("payment-service", exit_fn=exits.append)
    monkeypatch.setattr(payment_main, "failure_controller", controller)
    http = TestClient(payment_main.app)
    reply = http.post("/admin/failure", json={"enabled": True, "mode": "crash"})
    assert reply.status_code == 200 and reply.json()["mode"] == "crash"
    assert wait_for(lambda: exits == [1])


@pytest.mark.parametrize(
    "body",
    [{"cpu_intensity": 0}, {"cpu_intensity": 1.5}, {"memory_mb": 0}, {"memory_mb": 401}, {"max_duration_seconds": 0}, {"max_duration_seconds": 901}, {"mode": "explode"}],
)
def test_out_of_range_settings_are_rejected(client, body):
    http, _ = client
    assert http.post("/admin/failure", json={"enabled": True, **body}).status_code == 422


def test_existing_clear_call_still_works(client):
    http, controller = client
    http.post("/admin/failure", json={"enabled": True, "mode": "error"})
    assert http.get("/health").status_code == 500
    assert http.post("/admin/failure", json={"enabled": False}).status_code == 200
    assert http.get("/health").status_code == 200
