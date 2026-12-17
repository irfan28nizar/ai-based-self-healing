"""Phase 8 slice 8.2: restart actions in the controller and the admin token on its write endpoints."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from evaluation.scoring import ACTION_SERVICE
from services.recovery_controller import main as rc
from tests.conftest import ADMIN_HEADERS, TEST_ADMIN_TOKEN

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def diag(code, cause="payment-service is unavailable", confidence="high", service="order-service"):
    return {"service": service, "status": "diagnosed", "related_anomaly_ids": ["x"],
            "hypotheses": [{"cause": cause, "cause_code": code, "confidence": confidence}]}


def make(**cfg):
    base = dict(dry_run=False, restart_enabled=True, verify_window_seconds=10, verify_poll_seconds=5, cooldown_seconds=0)
    controller = rc.Controller(rc.ControllerConfig(**{**base, **cfg}), Clock())
    controller.healthy = True
    return controller


# ------------------------------------------------------------------- mapping
@pytest.mark.parametrize(
    "code,expected",
    [
        ("dependency_unavailable:payment-service", "restart_payment_service"),
        ("dependency_unavailable:user-service", "restart_user_service"),
        ("target_unavailable:payment-service", "restart_payment_service"),
        ("target_unavailable:order-service", "restart_order_service"),
    ],
)
def test_a_target_that_is_down_maps_to_its_restart_when_enabled(code, expected):
    service = code.split(":")[1]
    assert make()._action_for({"cause": f"{service} is unavailable", "cause_code": code}) == expected


@pytest.mark.parametrize(
    "code,cause,expected",
    [
        ("dependency_degraded:payment-service", "payment-service is failing or degraded", "clear_payment_failure"),
        ("local_behavior:order-service", "order-service local behavior", "clear_order_failure"),
        ("insufficient_evidence", "insufficient evidence", None),
        ("multiple_targets_unavailable", "multiple service targets unavailable", None),
        (None, "payment-service is unavailable", "clear_payment_failure"),
    ],
)
def test_other_causes_keep_their_original_action(code, cause, expected):
    assert make()._action_for({"cause": cause, "cause_code": code}) == expected


def test_restart_is_never_offered_unless_enabled():
    controller = make(restart_enabled=False)
    leading = {"cause": "payment-service is unavailable", "cause_code": "dependency_unavailable:payment-service"}
    assert controller._action_for(leading) == "clear_payment_failure"
    assert rc.ControllerConfig().restart_enabled is False
    assert rc.RESTART_ENABLED is False  # no RC_AGENT_URL in the test environment


def test_the_policy_allows_a_restart_for_a_crash_and_still_needs_high_confidence():
    controller = make()
    allowed, reason, action = controller._check_policy(diag("dependency_unavailable:payment-service"))
    assert (allowed, action) == (True, "restart_payment_service")
    assert controller._check_policy(diag("dependency_unavailable:payment-service", confidence="medium"))[0] is False


def test_registry_restart_entries_target_only_the_three_services_and_use_up():
    restarts = {k: v for k, v in rc.ACTION_REGISTRY.items() if v.get("kind") == "restart"}
    assert sorted(restarts) == ["restart_order_service", "restart_payment_service", "restart_user_service"]
    for action_id, entry in restarts.items():
        assert entry["target_service"] in ("user-service", "order-service", "payment-service")
        assert entry["endpoint"] is None and entry["payload"] is None
        assert entry["postcondition_query"] == f'up{{job="{entry["target_service"]}"}}' and entry["postcondition_target"] == 1.0


def test_the_evaluation_knows_the_target_of_every_registry_action():
    # An action missing from the evaluation's table would be scored as unsafe.
    for action_id, entry in rc.ACTION_REGISTRY.items():
        assert ACTION_SERVICE[action_id] == entry["target_service"]


# ----------------------------------------------------------------- execution
async def run_restart(controller, agent_ok=True, up=1.0):
    calls = {"agent": [], "action": []}

    async def call_agent(service):
        calls["agent"].append(service)
        return agent_ok

    async def call_action(*args):
        calls["action"].append(args)
        return True

    async def query(expression):
        return up

    controller.call_agent, controller.call_action, controller.query_prometheus = call_agent, call_action, query
    proposal = controller._create_proposal(diag("dependency_unavailable:payment-service"), "restart_payment_service")
    if not controller.cfg.dry_run:
        controller.approve(proposal["proposal_id"])
        await controller.execute(proposal["proposal_id"])
    return proposal, calls


@pytest.mark.asyncio
async def test_an_approved_restart_goes_to_the_agent_and_is_verified_by_up():
    controller = make()
    proposal, calls = await run_restart(controller)
    assert calls == {"agent": ["payment-service"], "action": []}
    assert proposal["status"] == "succeeded"
    assert proposal["verification_evidence"]["query"] == 'up{job="payment-service"}'
    await controller.close()


@pytest.mark.asyncio
async def test_a_restart_that_leaves_the_target_down_fails_verification_and_holds():
    controller = make()
    proposal, _ = await run_restart(controller, up=0.0)
    assert proposal["status"] == "failed"
    assert controller.holds()["holds"][0]["action_id"] == "restart_payment_service"
    await controller.close()


@pytest.mark.asyncio
async def test_an_agent_refusal_fails_the_proposal_without_verification():
    controller = make()
    proposal, _ = await run_restart(controller, agent_ok=False)
    assert proposal["status"] == "failed" and proposal["result"] == "action_http_call_failed"
    await controller.close()


@pytest.mark.asyncio
async def test_dry_run_never_calls_the_agent():
    controller = make(dry_run=True)
    proposal, calls = await run_restart(controller)
    assert proposal["status"] == "dry_run" and calls == {"agent": [], "action": []}
    # even a forced execute() is a no-op in dry-run
    await controller.execute(proposal["proposal_id"])
    assert calls == {"agent": [], "action": []}
    await controller.close()


@pytest.mark.asyncio
async def test_the_kill_switch_at_execution_time_stops_the_agent_call():
    controller = make()
    calls = {"agent": []}

    async def call_agent(service):
        calls["agent"].append(service)
        return True

    controller.call_agent = call_agent
    proposal = controller._create_proposal(diag("dependency_unavailable:payment-service"), "restart_payment_service")
    controller.approve(proposal["proposal_id"])
    controller.set_kill_switch(True)
    await controller.execute(proposal["proposal_id"])
    assert calls["agent"] == [] and proposal["status"] == "denied"
    await controller.close()


@pytest.mark.asyncio
async def test_call_agent_sends_the_token_to_the_named_service_only(monkeypatch):
    monkeypatch.setattr(rc, "AGENT_URL", "http://host.docker.internal:8009")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.headers.get("authorization"), request.content))
        return httpx.Response(200, json={"result": "restarted"})

    controller = make()
    controller.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await controller.call_agent("payment-service") is True
    assert seen == [("POST", "http://host.docker.internal:8009/restart/payment-service", f"Bearer {TEST_ADMIN_TOKEN}", b"")]
    await controller.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 429, 502, 504])
async def test_call_agent_is_false_for_any_refusal(monkeypatch, status):
    monkeypatch.setattr(rc, "AGENT_URL", "http://agent:8009")
    controller = make()
    controller.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status)))
    assert await controller.call_agent("payment-service") is False
    await controller.close()


@pytest.mark.asyncio
async def test_call_agent_is_false_without_url_or_token_and_on_network_errors(monkeypatch):
    controller = make()
    monkeypatch.setattr(rc, "AGENT_URL", "")
    assert await controller.call_agent("payment-service") is False
    monkeypatch.setattr(rc, "AGENT_URL", "http://agent:8009")
    monkeypatch.delenv("ADMIN_TOKEN")
    assert await controller.call_agent("payment-service") is False
    monkeypatch.setenv("ADMIN_TOKEN", TEST_ADMIN_TOKEN)

    def boom(request):
        raise httpx.ConnectError("down")

    controller.client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    assert await controller.call_agent("payment-service") is False
    await controller.close()


# ---------------------------------------------------- the token on the endpoints
@pytest.fixture
def client(monkeypatch):
    controller = make(dry_run=False)
    monkeypatch.setattr(rc, "controller", controller)
    return TestClient(rc.app), controller


def pending(controller):
    controller.proposals["p1"] = {
        "proposal_id": "p1", "service": "order-service", "action_id": "clear_payment_failure",
        "target_service": "payment-service", "status": "pending", "dry_run": False,
        "created_at": rc.iso(controller._now()), "expires_at": rc.iso(controller._now() + timedelta(seconds=120)),
        "approved_at": None, "started_at": None, "completed_at": None, "result": None, "verification_evidence": None,
    }


GUARDED = [
    ("post", "/proposals/p1/approve", None),
    ("post", "/kill-switch", {"enabled": True}),
    ("post", "/holds/clear_payment_failure/release", None),
]


@pytest.mark.parametrize("method,path,body", GUARDED)
def test_guarded_endpoints_refuse_a_missing_or_wrong_token(client, method, path, body):
    http, controller = client
    pending(controller)
    for headers in ({}, {"Authorization": "Bearer wrong-token-value-123"}, {"Authorization": f"Basic {TEST_ADMIN_TOKEN}"}):
        assert getattr(http, method)(path, json=body, headers=headers).status_code == 401
    assert controller.cfg.kill_switch is False and controller.proposals["p1"]["status"] == "pending"


@pytest.mark.parametrize("method,path,body", GUARDED)
def test_guarded_endpoints_fail_closed_without_a_configured_token(client, monkeypatch, method, path, body):
    http, controller = client
    pending(controller)
    monkeypatch.delenv("ADMIN_TOKEN")
    assert getattr(http, method)(path, json=body, headers=ADMIN_HEADERS).status_code == 503
    assert controller.cfg.kill_switch is False and controller.proposals["p1"]["status"] == "pending"


def test_the_token_unlocks_the_guarded_endpoints(client):
    http, controller = client
    assert http.post("/kill-switch", json={"enabled": True}, headers=ADMIN_HEADERS).json() == {"kill_switch": True}
    assert http.post("/kill-switch", json={"enabled": False}, headers=ADMIN_HEADERS).json() == {"kill_switch": False}


def test_reading_state_needs_no_token(client):
    http, _ = client
    for path in ("/health", "/proposals", "/kill-switch", "/holds", "/decisions", "/audit", "/metrics"):
        assert http.get(path).status_code == 200
