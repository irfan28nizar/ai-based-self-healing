"""Phase 8 slice 8.2: the host-side recovery agent can restart three named services and nothing else."""
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from recovery_agent import app as agent_app
from recovery_agent.app import ALLOWED_SERVICES, AgentConfig, build_command, create_app
from tests.conftest import ADMIN_HEADERS, TEST_ADMIN_TOKEN


class FakeRunner:
    def __init__(self, returncode=0, error=None):
        self.calls = []
        self.returncode = returncode
        self.error = error

    def __call__(self, command, timeout):
        self.calls.append((command, timeout))
        if self.error:
            raise self.error
        return subprocess.CompletedProcess(command, self.returncode, stdout="", stderr="boom")


class Time:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def setup(tmp_path):
    config = AgentConfig(
        compose_file="/repo/docker-compose.yml",
        min_interval_seconds=30,
        kill_file=str(tmp_path / "kill"),
        audit_file=str(tmp_path / "audit.log"),
        docker="/usr/bin/docker",
    )
    runner, clock = FakeRunner(), Time()
    client = TestClient(create_app(config, runner=runner, monotonic=clock))
    return client, runner, clock, config


def audit_lines(config):
    path = Path(config.audit_file)
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# --------------------------------------------------------------- the command
def test_the_command_is_one_fixed_argument_list():
    config = AgentConfig(compose_file="/repo/docker-compose.yml", docker="/usr/bin/docker")
    assert build_command(config, "payment-service") == [
        "/usr/bin/docker", "compose", "-f", "/repo/docker-compose.yml", "restart", "-t", "10", "payment-service",
    ]


@pytest.mark.parametrize(
    "name",
    ["prometheus", "grafana", "recovery-controller", "payment-service; rm -rf /", "payment-service ", "../payment-service", "", "Payment-Service", "payment-service\n--all"],
)
def test_anything_off_the_allowlist_is_refused(name):
    with pytest.raises(ValueError):
        build_command(AgentConfig(), name)


def test_allowlist_is_exactly_the_three_application_services():
    assert ALLOWED_SERVICES == ("user-service", "order-service", "payment-service")


def test_source_never_uses_a_shell_or_another_docker_verb():
    source = Path(agent_app.__file__).read_text()
    assert "shell=True" not in source and "os.system" not in source and "Popen" not in source
    # The only docker sub-commands that appear as arguments are "compose" and "restart".
    for verb in ('"exec"', '"run"', '"rm"', '"stop"', '"kill"', '"down"', '"up"', '"build"', '"cp"', '"pull"', '"start"'):
        assert verb not in source


# ----------------------------------------------------------------- the token
def test_restart_needs_the_admin_token(setup):
    client, runner, _, config = setup
    assert client.post("/restart/payment-service").status_code == 401
    assert client.post("/restart/payment-service", headers={"Authorization": "Bearer wrong-token-value-123"}).status_code == 401
    assert client.post("/restart/payment-service", headers={"Authorization": TEST_ADMIN_TOKEN}).status_code == 401  # no scheme
    assert runner.calls == []
    assert [r["outcome"] for r in audit_lines(config)] == ["refused_401"] * 3


def test_without_a_configured_token_every_write_is_refused(setup, monkeypatch):
    client, runner, _, _ = setup
    monkeypatch.delenv("ADMIN_TOKEN")
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 503
    monkeypatch.setenv("ADMIN_TOKEN", "short")
    assert client.post("/restart/payment-service", headers={"Authorization": "Bearer short"}).status_code == 503
    assert client.post("/kill-switch", json={"enabled": True}, headers=ADMIN_HEADERS).status_code == 503
    assert runner.calls == []


def test_the_token_is_never_written_to_the_audit_file(setup):
    client, _, _, config = setup
    client.post("/restart/payment-service", headers=ADMIN_HEADERS)
    client.post("/restart/payment-service", headers={"Authorization": "Bearer another-wrong-token-1"})
    text = Path(config.audit_file).read_text()
    assert TEST_ADMIN_TOKEN not in text and "another-wrong-token-1" not in text


# ------------------------------------------------------------------ restarts
@pytest.mark.parametrize("service", ALLOWED_SERVICES)
def test_an_allowed_service_is_restarted(setup, service):
    client, runner, _, config = setup
    reply = client.post(f"/restart/{service}", headers=ADMIN_HEADERS)
    assert reply.status_code == 200 and reply.json() == {"service": service, "result": "restarted"}
    assert len(runner.calls) == 1 and runner.calls[0][0] == build_command(config, service)
    assert [r["outcome"] for r in audit_lines(config)] == ["started", "restarted"]


@pytest.mark.parametrize("name", ["prometheus", "grafana", "payment-service%3Brm", "all", "recovery-controller"])
def test_unknown_services_are_refused_without_running_anything(setup, name):
    client, runner, _, config = setup
    assert client.post(f"/restart/{name}", headers=ADMIN_HEADERS).status_code == 404
    assert runner.calls == []
    assert audit_lines(config)[-1]["outcome"] == "refused_not_allowed"


def test_other_verbs_and_paths_do_not_exist(setup):
    client, runner, _, _ = setup
    for method, path in (("post", "/stop/payment-service"), ("post", "/exec"), ("post", "/run"), ("get", "/restart/payment-service"), ("delete", "/restart/payment-service")):
        assert getattr(client, method)(path, headers=ADMIN_HEADERS).status_code in (404, 405)
    assert runner.calls == []


def test_a_second_restart_inside_the_interval_is_rate_limited(setup):
    client, runner, clock, config = setup
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 200
    clock.t += 10
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 429
    assert client.post("/restart/user-service", headers=ADMIN_HEADERS).status_code == 200  # separate per service
    clock.t += 25
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 200
    assert len(runner.calls) == 3
    assert "refused_rate_limited" in [r["outcome"] for r in audit_lines(config)]


def test_a_failed_restart_is_reported_and_audited(setup):
    client, runner, _, config = setup
    runner.returncode = 1
    reply = client.post("/restart/payment-service", headers=ADMIN_HEADERS)
    assert reply.status_code == 502 and reply.json()["result"] == "failed"
    assert audit_lines(config)[-1]["outcome"] == "failed"


def test_a_timeout_is_reported(setup):
    client, runner, _, config = setup
    runner.error = subprocess.TimeoutExpired("docker", 1)
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 504
    assert audit_lines(config)[-1]["outcome"] == "timeout"


# --------------------------------------------------------------- kill switch
def test_the_kill_switch_blocks_every_restart_until_released(setup):
    client, runner, _, config = setup
    assert client.post("/kill-switch", json={"enabled": True}).status_code == 401
    assert client.post("/kill-switch", json={"enabled": True}, headers=ADMIN_HEADERS).json() == {"kill_switch": True}
    assert client.get("/health").json()["kill_switch"] is True
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 403
    assert runner.calls == []
    assert client.post("/kill-switch", json={"enabled": False}, headers=ADMIN_HEADERS).json() == {"kill_switch": False}
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 200


def test_touching_the_kill_file_by_hand_also_blocks(setup):
    client, runner, _, config = setup
    Path(config.kill_file).touch()
    assert client.post("/restart/payment-service", headers=ADMIN_HEADERS).status_code == 403
    assert runner.calls == []


def test_health_is_open_and_lists_the_allowlist(setup):
    client, _, _, _ = setup
    body = client.get("/health").json()
    assert body["status"] == "ok" and body["allowed_services"] == list(ALLOWED_SERVICES)
