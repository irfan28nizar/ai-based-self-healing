from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from collections import deque
from dataclasses import dataclass, replace
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge
from pydantic import BaseModel

from services.shared.auth import admin_token, require_admin
from services.shared.clock import Clock
from services.shared.observability import metrics_response
from services.shared.versioning import stamp
from strategy import STRATEGY_DOCS, classify, rank as rank_strategies
from strategy.catalogue import CANDIDATES, FAULT_CLASSES

RULES_VERSION = "controller-rules.4"

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration — all values are configurable via environment variables.
# ---------------------------------------------------------------------------
ANALYZER_URL = os.getenv("ANALYZER_URL", "http://localhost:8005").rstrip("/")
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
SERVICE_URLS: dict[str, str] = {
    "user-service": os.getenv("USER_SERVICE_URL", "http://localhost:8001").rstrip("/"),
    "payment-service": os.getenv("PAYMENT_SERVICE_URL", "http://localhost:8003").rstrip("/"),
    "order-service": os.getenv("ORDER_SERVICE_URL", "http://localhost:8002").rstrip("/"),
}

# Recovery agent (Phase 8, slice 8.2): the host-side process that can restart exactly
# three containers. Empty means restart actions are not offered at all.
AGENT_URL = os.getenv("RC_AGENT_URL", "").rstrip("/")
AGENT_TIMEOUT = max(1, float(os.getenv("RC_AGENT_TIMEOUT_SECONDS", "90")))
RESTART_ENABLED = bool(AGENT_URL)

# Twin-driven strategy selection (Phase 8, slice 8.5). Off by default: the controller then maps a
# cause to its action exactly as in controller-rules.3. When on, every candidate strategy for the
# diagnosed fault is simulated in the twin, ranked, and the winner is proposed through the same gates.
STRATEGY_SELECTION = os.getenv("RC_STRATEGY_SELECTION", "false").lower() in ("true", "1", "yes")
STRATEGY_RATE_PER_SECOND = max(0.1, float(os.getenv("RC_STRATEGY_RATE_PER_SECOND", "3")))
STRATEGY_HORIZON_SECONDS = max(30, min(600, int(os.getenv("RC_STRATEGY_HORIZON_SECONDS", "180"))))

# Safety gates — both default to the safe/inactive state.
DRY_RUN = os.getenv("RC_DRY_RUN", "true").lower() not in ("false", "0", "no")
KILL_SWITCH = os.getenv("RC_KILL_SWITCH", "false").lower() in ("true", "1", "yes")

EVALUATION_INTERVAL = max(1, int(os.getenv("RC_EVALUATION_INTERVAL_SECONDS", "15")))
REQUEST_TIMEOUT = max(1, float(os.getenv("RC_REQUEST_TIMEOUT_SECONDS", "3")))
APPROVAL_EXPIRY_SECONDS = max(10, int(os.getenv("RC_APPROVAL_EXPIRY_SECONDS", "120")))
COOLDOWN_SECONDS = max(0, int(os.getenv("RC_COOLDOWN_SECONDS", "300")))
# Incident-scoped limits (Phase 7, slice 7.6). An incident, for the controller, is a
# period in which a diagnosis keeps implying the same action; it ends after
# INCIDENT_QUIET_SECONDS without one.
MAX_PROPOSALS_PER_INCIDENT = max(1, int(os.getenv("RC_MAX_PROPOSALS_PER_INCIDENT", "3")))
INCIDENT_QUIET_SECONDS = max(1, int(os.getenv("RC_INCIDENT_QUIET_SECONDS", "120")))
ALLOWED_CONFIDENCE: set[str] = set(os.getenv("RC_ALLOWED_CONFIDENCE", "high").split(","))
VERIFY_WINDOW_SECONDS = max(1, int(os.getenv("RC_VERIFY_WINDOW_SECONDS", "60")))
VERIFY_POLL_SECONDS = max(1, int(os.getenv("RC_VERIFY_POLL_SECONDS", "5")))

# ---------------------------------------------------------------------------
# Action registry — the ONLY actions the controller may ever execute.
#
# Each entry is either one allowlisted /admin/failure call or (kind "restart") a
# request to the recovery agent, plus the Prometheus postcondition that confirms
# recovery. The controller itself has no Docker access and runs no shell commands;
# restart actions go through the agent (slice 8.2). No URLs with identifiers.
# ---------------------------------------------------------------------------
# Completed proposals kept in memory; the oldest finished ones are dropped past this.
PROPOSAL_RETENTION = 200
# A dry-run proposal is closed once its diagnosis has been absent this many
# evaluation intervals, so one incident produces one proposal.
DRY_RUN_CLOSE_AFTER_INTERVALS = 2
ACTIVE_STATUSES = ("dry_run", "pending", "approved", "executing")

# Postcondition (F3): the target's own 5xx ratio over a short window must be 0
# while its scrape target is up. `up` alone cannot show recovery because injected
# failures keep /metrics reachable. No traffic in the window, or a missing
# series, yields no sample and so can never count as recovery. A separate
# liveness query reads `up` so a target that is down is an observed failure
# rather than missing data. The window must fit inside RC_VERIFY_WINDOW_SECONDS,
# since old failures age out of it first.
POSTCONDITION_WINDOW = "30s"
POSTCONDITION_QUERY_TEMPLATE = (
    '(sum(increase(http_requests_total{{service="{service}",status_code=~"5.."}}[{window}])) or vector(0))'
    ' / sum(increase(http_requests_total{{service="{service}"}}[{window}]))'
    ' and on() (up{{job="{service}"}} == 1)'
)


APPROVER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")


def clean_approver(value: str | None) -> str:
    """Return a bounded approver name, or "unspecified". Claimed, not authenticated."""
    if value is None:
        return "unspecified"
    value = value.strip()
    if not APPROVER_PATTERN.match(value):
        raise ValueError("invalid_approver")
    return value


def postcondition_query(service: str) -> str:
    return POSTCONDITION_QUERY_TEMPLATE.format(service=service, window=POSTCONDITION_WINDOW)


ACTION_REGISTRY: dict[str, dict[str, Any]] = {
    "clear_payment_failure": {
        "action_id": "clear_payment_failure",
        "target_service": "payment-service",
        "endpoint": "/admin/failure",
        "payload": {"enabled": False},
        "liveness_query": 'up{job="payment-service"}',
        "postcondition_query": postcondition_query("payment-service"),
        "postcondition_target": 0.0,
    },
    "clear_user_failure": {
        "action_id": "clear_user_failure",
        "target_service": "user-service",
        "endpoint": "/admin/failure",
        "payload": {"enabled": False},
        "liveness_query": 'up{job="user-service"}',
        "postcondition_query": postcondition_query("user-service"),
        "postcondition_target": 0.0,
    },
    "clear_order_failure": {
        "action_id": "clear_order_failure",
        "target_service": "order-service",
        "endpoint": "/admin/failure",
        "payload": {"enabled": False},
        "liveness_query": 'up{job="order-service"}',
        "postcondition_query": postcondition_query("order-service"),
        "postcondition_target": 0.0,
    },
}

# Restart actions (slice 8.2). They never call a service: the controller asks the
# recovery agent, which can restart only these three named containers. Recovery is
# observed through `up`, which does not depend on traffic.
def _restart_entry(service: str) -> dict[str, Any]:
    action_id = f"restart_{service.replace('-service', '')}_service"
    return {
        "action_id": action_id,
        "kind": "restart",
        "target_service": service,
        "endpoint": None,
        "payload": None,
        "liveness_query": f'up{{job="{service}"}}',
        "postcondition_query": f'up{{job="{service}"}}',
        "postcondition_target": 1.0,
    }


for _service in ("user-service", "order-service", "payment-service"):
    _entry = _restart_entry(_service)
    ACTION_REGISTRY[_entry["action_id"]] = _entry

# Mitigation actions (slice 8.4): bounded stabilisers served by each service's own
# /admin/mitigation endpoint. They expire by themselves and remove no fault, so the twin ranks
# them below an action that restores health unless they score better.
MITIGATION_SECONDS = 120
LATENCY_POSTCONDITION = (
    'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{service="{service}"}}[30s]))) < bool 1'
)


def _mitigation_entry(strategy: str, service: str, payload: dict[str, Any], postcondition: str) -> dict[str, Any]:
    action_id = f"{strategy}_{service.replace('-service', '')}_service"
    return {
        "action_id": action_id,
        "kind": "mitigation",
        "target_service": service,
        "endpoint": "/admin/mitigation",
        "payload": {**payload, "max_duration_seconds": MITIGATION_SECONDS},
        "liveness_query": f'up{{job="{service}"}}',
        "postcondition_query": postcondition,
        "postcondition_target": 1.0,
    }


for _service in ("user-service", "order-service", "payment-service"):
    for _entry in (
        _mitigation_entry("throttle", _service, {"kind": "throttle"},
                          f'rate(process_cpu_seconds_total{{job="{_service}"}}[30s]) < bool 0.4'),
        _mitigation_entry("shed_load", _service, {"kind": "shed_load", "shed_fraction": 0.5},
                          LATENCY_POSTCONDITION.format(service=_service)),
    ):
        ACTION_REGISTRY[_entry["action_id"]] = _entry
_entry = _mitigation_entry("fail_fast", "order-service", {"kind": "fail_fast"},
                           LATENCY_POSTCONDITION.format(service="order-service"))
ACTION_REGISTRY[_entry["action_id"]] = _entry

RESTART_ACTION_BY_SERVICE: dict[str, str] = {
    "user-service": "restart_user_service",
    "order-service": "restart_order_service",
    "payment-service": "restart_payment_service",
}
# Cause codes that mean the target is down (`up` is 0), which only a restart can fix.
RESTART_CAUSE_PREFIXES = ("dependency_unavailable:", "target_unavailable:")

def action_for_strategy(strategy: str, service: str) -> str | None:
    """The registry action that carries out a strategy on a service; None for `wait`."""
    name = service.replace("-service", "")
    action_id = {
        "clear": f"clear_{name}_failure",
        "restart": f"restart_{name}_service",
        "shed_load": f"shed_load_{name}_service",
        "throttle": f"throttle_{name}_service",
        "fail_fast": "fail_fast_order_service",
    }.get(strategy)
    return action_id if action_id in ACTION_REGISTRY else None


# Maps the leading service-name prefix of a hypothesis cause string to an action ID.
# Only services with allowlisted actions are present; all other causes are skipped.
CAUSE_ACTION_MAP: dict[str, str] = {
    "payment-service": "clear_payment_failure",
    "user-service": "clear_user_failure",
    "order-service": "clear_order_failure",
}

# ---------------------------------------------------------------------------
# Prometheus metrics — all bounded, no per-request or customer identifiers.
# ---------------------------------------------------------------------------
RC_CONTROLLER_HEALTHY = Gauge(
    "rc_controller_healthy",
    "1 if the recovery controller inputs are reachable and the analyzer is healthy.",
)
RC_ACTION_HELD = Gauge(
    "rc_action_held",
    "1 while an action is held after a failed verification (release it or let the incident end).",
    ("action_id",),
)
RC_KILL_SWITCH_ACTIVE = Gauge(
    "rc_kill_switch_active",
    "1 if the kill switch is currently active.",
)
RC_DRY_RUN_ACTIVE = Gauge(
    "rc_dry_run_active",
    "1 if the controller is in dry-run mode (proposes but does not execute).",
)
RC_PROPOSALS_CREATED = Counter(
    "rc_proposals_created_total",
    "Number of recovery proposals generated.",
    ("service", "action"),
)
RC_PROPOSALS_DENIED = Counter(
    "rc_proposals_denied_total",
    "Number of recovery proposals denied by the policy engine.",
    ("service", "reason"),
)
RC_STRATEGY_SCORE = Gauge(
    "rc_strategy_score",
    "Twin score of each candidate strategy for the latest diagnosed fault (lower is better).",
    ("service", "strategy"),
)
RC_STRATEGY_WINNER = Gauge(
    "rc_strategy_winner",
    "1 for the strategy the twin ranked first for the latest diagnosed fault of a service.",
    ("service", "strategy"),
)
RC_PREDICTED_SECONDS = Gauge(
    "rc_prediction_predicted_seconds",
    "Twin's predicted recovery time for the last executed action.",
    ("action",),
)
RC_MEASURED_SECONDS = Gauge(
    "rc_prediction_measured_seconds",
    "Measured time from execution start to the end of verification for the last executed action.",
    ("action",),
)
RC_ACTIONS = Counter(
    "rc_actions_total",
    "Number of completed recovery action attempts and their outcomes.",
    ("service", "action", "result"),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def new_id() -> str:
    return uuid.uuid4().hex[:16]


@dataclass(frozen=True)
class ControllerConfig:
    """Controller policy settings. Defaults match docker-compose.yml."""

    dry_run: bool = True
    kill_switch: bool = False
    evaluation_interval: int = 15
    approval_expiry_seconds: int = 120
    cooldown_seconds: int = 300
    allowed_confidence: frozenset = frozenset({"high"})
    verify_window_seconds: int = 60
    verify_poll_seconds: int = 5
    max_proposals_per_incident: int = 3
    incident_quiet_seconds: int = 120
    # Offer restart actions for a service that is down. Off unless an agent is set.
    restart_enabled: bool = False
    # Rank candidate strategies in the twin and propose the winner (slice 8.5).
    strategy_selection: bool = False
    strategy_rate_per_second: float = 3.0
    strategy_horizon_seconds: int = 180

    @classmethod
    def from_globals(cls) -> "ControllerConfig":
        """Current module-level (environment-derived) settings."""
        return cls(
            dry_run=DRY_RUN,
            kill_switch=KILL_SWITCH,
            evaluation_interval=EVALUATION_INTERVAL,
            approval_expiry_seconds=APPROVAL_EXPIRY_SECONDS,
            cooldown_seconds=COOLDOWN_SECONDS,
            allowed_confidence=frozenset(ALLOWED_CONFIDENCE),
            verify_window_seconds=VERIFY_WINDOW_SECONDS,
            verify_poll_seconds=VERIFY_POLL_SECONDS,
            max_proposals_per_incident=MAX_PROPOSALS_PER_INCIDENT,
            incident_quiet_seconds=INCIDENT_QUIET_SECONDS,
            restart_enabled=RESTART_ENABLED,
            strategy_selection=STRATEGY_SELECTION,
            strategy_rate_per_second=STRATEGY_RATE_PER_SECOND,
            strategy_horizon_seconds=STRATEGY_HORIZON_SECONDS,
        )


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------
class Controller:
    def __init__(
        self,
        config: ControllerConfig | None = None,
        clock: Clock | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self._config = config
        self.clock = clock
        self._id_factory = id_factory
        # Runtime kill-switch state; None means "use the configured value" (F5).
        self._kill_switch_override: bool | None = None
        # Strong references to running execution tasks (F8): the event loop only
        # keeps weak references, so an unreferenced task can be garbage-collected.
        self._tasks: set[asyncio.Task] = set()
        self.client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
        self.healthy = False
        self.last_successful_evaluation: str | None = None
        self.proposals: dict[str, dict[str, Any]] = {}
        # Latest strategy ranking per diagnosed service (slice 8.5), for GET /strategies.
        self.rankings: dict[str, dict[str, Any]] = {}
        self.audit: deque[dict[str, Any]] = deque(maxlen=200)
        # Policy decisions (proposed / denied with reason), recorded only when a
        # service's decision changes so a steady denial is one entry, not one per
        # evaluation. Read by the incident recorder; bounded.
        self.decisions: deque[dict[str, Any]] = deque(maxlen=200)
        self._last_decision: dict[str, tuple[str, str]] = {}
        # action_id -> {"proposals": n, "last_implied": datetime | None, "held_since": iso | None}
        self._incidents: dict[str, dict[str, Any]] = {}
        for action in ACTION_REGISTRY:
            RC_ACTION_HELD.labels(action).set(0)
        # cooldowns maps action_id → datetime of last completed action.
        self.cooldowns: dict[str, datetime] = {}
        # proposal_id -> last time its diagnosis was still implicating the action.
        self._last_seen: dict[str, datetime] = {}

    @property
    def cfg(self) -> ControllerConfig:
        """Explicit config if given, else the live module-level settings."""
        base = self._config if self._config is not None else ControllerConfig.from_globals()
        if self._kill_switch_override is not None:
            return replace(base, kill_switch=self._kill_switch_override)
        return base

    def set_kill_switch(self, enabled: bool) -> None:
        """Engage or release the kill switch at runtime, without a restart (F5).

        Takes effect on the next policy check, approval and execution. Every
        change is audited.
        """
        previous = self.cfg.kill_switch
        self._kill_switch_override = bool(enabled)
        RC_KILL_SWITCH_ACTIVE.set(1 if enabled else 0)
        self._record_audit(
            "-",
            "kill_switch_changed",
            "-",
            "-",
            f"kill_switch {previous} -> {bool(enabled)}",
        )
        logger.warning("Kill switch set to %s", bool(enabled))

    def _new_id(self) -> str:
        return self._id_factory() if self._id_factory is not None else new_id()

    def _now(self) -> datetime:
        return self.clock.now() if self.clock is not None else now()

    async def _sleep(self, seconds: float) -> None:
        if self.clock is not None:
            await self.clock.sleep(seconds)
        else:
            await asyncio.sleep(seconds)

    def spawn(self, coroutine) -> asyncio.Task:
        """Run a coroutine in the background, retained until it finishes."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Background task failed", exc_info=task.exception())

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.client.aclose()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _record_audit(
        self,
        proposal_id: str,
        event: str,
        service: str,
        action_id: str,
        detail: str = "",
    ) -> None:
        """Append one structured audit record. Never logs secrets or payloads."""
        self.audit.append(
            {
                "record_id": self._new_id(),
                "proposal_id": proposal_id,
                "event": event,
                "service": service,
                "action_id": action_id,
                "timestamp": iso(self._now()),
                "detail": detail,
            }
        )

    def _select_strategy(self, diagnosis: dict[str, Any]) -> dict[str, Any] | None:
        """Simulate and rank every candidate for a classified fault (slice 8.5).

        Returns None when selection is off or the diagnosis is not a known fault class, so the
        original cause-to-action mapping applies. Otherwise returns the ranking and the action of
        the best candidate that can be carried out (None when waiting wins). Pure and deterministic.
        """
        if not self.cfg.strategy_selection:
            return None
        classified = classify(diagnosis)
        if classified is None:
            return None
        fault_class, faulty_service = classified
        available = {
            strategy for strategy in CANDIDATES[fault_class]
            if strategy == "wait"
            or (action_for_strategy(strategy, faulty_service) is not None
                and (strategy != "restart" or self.cfg.restart_enabled))
        }
        ranking = rank_strategies(
            fault_class, available=available, rate_per_second=self.cfg.strategy_rate_per_second,
            horizon_seconds=self.cfg.strategy_horizon_seconds,
        )
        ranking = {**ranking, "faulty_service": faulty_service}
        for row in ranking["candidates"]:
            row["action_id"] = action_for_strategy(row["strategy"], faulty_service)
        service = diagnosis.get("service", "unknown")
        self.rankings[service] = ranking
        for row in ranking["candidates"]:
            RC_STRATEGY_SCORE.labels(service, row["strategy"]).set(row["score"])
            RC_STRATEGY_WINNER.labels(service, row["strategy"]).set(1 if row["rank"] == 1 else 0)
        return {"ranking": ranking, "action_id": action_for_strategy(ranking["winner"], faulty_service)}

    def _action_for(self, leading: dict[str, Any], diagnosis: dict[str, Any] | None = None) -> str | None:
        """Pick the action for a leading hypothesis.

        With strategy selection on and a diagnosis given, the twin's winner decides instead.

        A target that is down (cause code `*_unavailable:<service>`) maps to a restart
        when restart actions are enabled; clearing an injected failure cannot reach a
        stopped container. Everything else keeps the original cause-text mapping.
        """
        if diagnosis is not None:
            selection = self._select_strategy(diagnosis)
            if selection is not None:
                return selection["action_id"]
        if self.cfg.restart_enabled:
            code = leading.get("cause_code") or ""
            for prefix in RESTART_CAUSE_PREFIXES:
                if code.startswith(prefix):
                    return RESTART_ACTION_BY_SERVICE.get(code[len(prefix):])
        return self._cause_to_action(leading.get("cause", ""))

    def _cause_to_action(self, cause: str) -> str | None:
        """Return the action_id for the first matching service prefix in the cause."""
        for prefix, action_id in CAUSE_ACTION_MAP.items():
            if cause.startswith(prefix):
                return action_id
        return None

    # ------------------------------------------------------------------
    # I/O — all patchable in tests via monkeypatch
    # ------------------------------------------------------------------
    async def read_diagnoses(self) -> dict[str, Any]:
        try:
            response = await self.client.get(f"{ANALYZER_URL}/diagnoses")
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise RuntimeError(f"Analyzer read failed: {error}") from error

    async def query_prometheus(self, expression: str) -> float | None:
        """Instant query; returns the first scalar result or None on any failure."""
        try:
            response = await self.client.get(
                f"{PROMETHEUS_URL}/api/v1/query",
                params={"query": expression},
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") != "success":
                return None
            results = payload["data"].get("result", [])
            if not results:
                return None
            value = float(results[0]["value"][1])
            # 0/0 (no traffic) is NaN: not an observation, never recovery.
            return None if value != value else value
        except Exception:
            return None

    async def call_action(
        self,
        target_service: str,
        endpoint: str,
        payload: dict[str, Any],
    ) -> bool:
        """
        Make the allowlisted /admin/failure call.
        Returns True on HTTP 2xx, False on any error.
        No arbitrary commands, no Docker socket access.
        """
        base_url = SERVICE_URLS.get(target_service, "")
        if not base_url:
            logger.error("No URL configured for service %r — action blocked.", target_service)
            return False
        try:
            response = await self.client.post(f"{base_url}{endpoint}", json=payload)
            return response.is_success
        except (httpx.HTTPError, httpx.RequestError) as error:
            logger.warning("Action HTTP call failed for %s: %s", target_service, error)
            return False

    async def call_agent(self, target_service: str) -> bool:
        """Ask the recovery agent to restart one named service. True only on HTTP 2xx.

        The agent enforces its own allowlist, token, rate limit and kill switch. This is
        the only path from the controller to a container, and it is never used in dry-run.
        """
        token = admin_token()
        if not AGENT_URL or not token:
            logger.error("Recovery agent URL or admin token not configured — restart blocked.")
            return False
        try:
            response = await self.client.post(
                f"{AGENT_URL}/restart/{target_service}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=AGENT_TIMEOUT,
            )
            return response.is_success
        except (httpx.HTTPError, httpx.RequestError) as error:
            logger.warning("Recovery agent call failed for %s: %s", target_service, error)
            return False

    # ------------------------------------------------------------------
    # Policy engine — 7 ordered gates; all must pass to allow a proposal.
    # ------------------------------------------------------------------
    def _check_policy(
        self, diagnosis: dict[str, Any]
    ) -> tuple[bool, str, str | None]:
        """
        Run all 7 ordered policy gates.
        Returns (allowed, denial_reason, action_id).
        denial_reason is "" and action_id is set when allowed=True.
        """
        # Gate 1: Kill switch — stops all execution immediately.
        if self.cfg.kill_switch:
            return False, "kill_switch_active", None

        # Gate 2: Controller inputs must be healthy (analyzer reachable).
        if not self.healthy:
            return False, "controller_inputs_unhealthy", None

        # Gate 3: Diagnosis status must be "diagnosed", not "insufficient_evidence".
        if diagnosis.get("status") != "diagnosed":
            return False, f"status_{diagnosis.get('status', 'unknown')}", None

        # Gate 4: Leading hypothesis confidence must be in the configured allowlist.
        hypotheses = diagnosis.get("hypotheses", [])
        if not hypotheses:
            return False, "no_hypotheses", None
        leading = hypotheses[0]
        confidence = leading.get("confidence", "unknown")
        if confidence not in self.cfg.allowed_confidence:
            return False, f"confidence_{confidence}_not_in_allowlist", None

        # Gate 5: Cause must map to an allowlisted action.
        action_id = self._action_for(leading, diagnosis)
        if action_id is None:
            if self.cfg.strategy_selection and classify(diagnosis) is not None:
                return False, "strategy_prefers_waiting", None
            return False, "no_action_mapped_to_cause", None

        # Gate 6: No existing dry-run/pending/approved/executing proposal for the same action.
        for proposal in self.proposals.values():
            if (
                proposal["action_id"] == action_id
                and proposal["status"] in ACTIVE_STATUSES
            ):
                return False, "duplicate_active_proposal", None

        # Gate 7: Cooldown window must have fully elapsed since the last action.
        last_time = self.cooldowns.get(action_id)
        if last_time is not None:
            elapsed = (self._now() - last_time).total_seconds()
            if elapsed < self.cfg.cooldown_seconds:
                remaining = int(self.cfg.cooldown_seconds - elapsed)
                return False, f"cooldown_{remaining}s_remaining", None

        # Gates 8 and 9 (Phase 7): incident-scoped limits. They sit after the
        # cooldown so an ordinary cooldown is reported first.
        state = self._incidents.get(action_id)
        if state is not None:
            if state["held_since"] is not None:
                return False, "action_held_after_failed_verification", None
            if state["proposals"] >= self.cfg.max_proposals_per_incident:
                return False, "incident_proposal_limit_reached", None

        return True, "", action_id

    # ------------------------------------------------------------------
    # Incident-scoped limits (slice 7.6)
    # ------------------------------------------------------------------
    def _incident_state(self, action_id: str) -> dict[str, Any]:
        # No clock read here: `last_implied` is filled in by _track_incidents.
        state = self._incidents.get(action_id)
        if state is None:
            state = {"proposals": 0, "last_implied": None, "held_since": None}
            self._incidents[action_id] = state
        return state

    def _track_incidents(self, diagnoses: list[dict[str, Any]], at: datetime) -> None:
        """Keep each action's incident alive while a diagnosis implies it; end it after a quiet period."""
        implied = {a for a in (self._leading_action(d) for d in diagnoses) if a}
        for action_id in implied:
            self._incident_state(action_id)["last_implied"] = at
        for action_id in list(self._incidents):
            state = self._incidents[action_id]
            if action_id in implied:
                continue
            if state["last_implied"] is None:
                state["last_implied"] = at  # created outside a tracked evaluation; start the quiet period now
            if (at - state["last_implied"]).total_seconds() >= self.cfg.incident_quiet_seconds:
                if state["held_since"] is not None:
                    self._record_audit("-", "hold_cleared_incident_ended", ACTION_REGISTRY[action_id]["target_service"], action_id, "incident ended without a human release")
                del self._incidents[action_id]
                RC_ACTION_HELD.labels(action_id).set(0)

    def _set_hold(self, action_id: str, proposal_id: str, service: str) -> None:
        state = self._incident_state(action_id)
        state["held_since"] = iso(self._now())
        RC_ACTION_HELD.labels(action_id).set(1)
        self._record_audit(
            proposal_id,
            "hold_set",
            service,
            action_id,
            "verification failed: further proposals for this action are held until a human releases the hold or the incident ends",
        )

    def release_hold(self, action_id: str, releaser: str | None = None) -> dict[str, Any]:
        """Human release of a hold. Raises KeyError if the action is not held.

        The per-incident proposal count is kept, so the cap still applies.
        """
        name = clean_approver(releaser)
        state = self._incidents.get(action_id)
        if state is None or state["held_since"] is None:
            raise KeyError(action_id)
        held_since, state["held_since"] = state["held_since"], None
        RC_ACTION_HELD.labels(action_id).set(0)
        self._record_audit("-", "hold_released", ACTION_REGISTRY[action_id]["target_service"], action_id, f"released_by={name} held_since={held_since}")
        return self.holds()

    def holds(self) -> dict[str, Any]:
        return {
            "holds": [
                {"action_id": a, "held_since": s["held_since"], "proposals_this_incident": s["proposals"]}
                for a, s in sorted(self._incidents.items())
                if s["held_since"] is not None
            ],
            "limits": {
                "max_proposals_per_incident": self.cfg.max_proposals_per_incident,
                "incident_quiet_seconds": self.cfg.incident_quiet_seconds,
            },
            "incidents": {a: s["proposals"] for a, s in sorted(self._incidents.items())},
        }

    # ------------------------------------------------------------------
    # Proposal lifecycle
    # ------------------------------------------------------------------
    def _create_proposal(
        self, diagnosis: dict[str, Any], action_id: str
    ) -> dict[str, Any]:
        """
        Create and store a new proposal. Status is "dry_run" in dry-run mode,
        or "pending" in live mode. Expiry is set at creation time.
        """
        proposal_id = self._new_id()
        action_def = ACTION_REGISTRY[action_id]
        service = diagnosis.get("service", "unknown")
        leading = (diagnosis.get("hypotheses") or [{}])[0]
        proposal: dict[str, Any] = {
            "proposal_id": proposal_id,
            "service": service,
            "action_id": action_id,
            "target_service": action_def["target_service"],
            "diagnosis_ids": diagnosis.get("related_anomaly_ids", []),
            "confidence": leading.get("confidence"),
            "cause": leading.get("cause"),
            "cause_code": leading.get("cause_code"),
            **stamp(RULES_VERSION, self.cfg),
            "status": "dry_run" if self.cfg.dry_run else "pending",
            "dry_run": self.cfg.dry_run,
            "created_at": iso(self._now()),
            "expires_at": iso(self._now() + timedelta(seconds=self.cfg.approval_expiry_seconds)),
            "approved_at": None,
            "started_at": None,
            "completed_at": None,
            "result": None,
            "verification_evidence": None,
        }
        selection = self._select_strategy(diagnosis)
        if selection is not None:
            proposal["strategy"] = selection["ranking"]
        self.proposals[proposal_id] = proposal
        self._incident_state(action_id)["proposals"] += 1
        RC_PROPOSALS_CREATED.labels(service, action_id).inc()
        self._record_audit(
            proposal_id,
            "created",
            service,
            action_id,
            f"dry_run={self.cfg.dry_run} cause={leading.get('cause')!r}",
        )
        logger.info(
            "Proposal %s created: action=%s service=%s dry_run=%s",
            proposal_id,
            action_id,
            service,
            self.cfg.dry_run,
        )
        return proposal

    def approve(self, proposal_id: str, approver: str | None = None) -> dict[str, Any]:
        """
        Approve a pending proposal. `approver` is a claimed name (no authentication
        until Phase 8); it is validated and stored, "unspecified" when absent.
        Raises KeyError if not found.
        Raises ValueError with reason if the approval cannot proceed.
        """
        proposal = self.proposals.get(proposal_id)
        if proposal is None:
            raise KeyError(proposal_id)
        if proposal["status"] not in ("pending",):
            raise ValueError(f"Cannot approve proposal with status {proposal['status']!r}")
        approver_name = clean_approver(approver)  # validate before any state change
        if self.cfg.kill_switch:
            raise ValueError("kill_switch_active")
        # Stale approvals are rejected; the expiry was set at proposal creation.
        expires = datetime.fromisoformat(proposal["expires_at"].replace("Z", "+00:00"))
        if self._now() > expires:
            proposal["status"] = "expired"
            proposal["completed_at"] = iso(self._now())
            self._record_audit(
                proposal_id,
                "expired",
                proposal["service"],
                proposal["action_id"],
                "approval attempted after proposal expiry",
            )
            raise ValueError("proposal_expired")
        proposal["status"] = "approved"
        proposal["approved_at"] = iso(self._now())
        proposal["approver"] = approver_name
        self._record_audit(
            proposal_id,
            "approved",
            proposal["service"],
            proposal["action_id"],
            f"approver={proposal['approver']}",
        )
        logger.info("Proposal %s approved", proposal_id)
        return proposal

    # ------------------------------------------------------------------
    # Execution and verification
    # ------------------------------------------------------------------
    async def execute(self, proposal_id: str) -> None:
        """
        Execute an approved proposal. Called as an asyncio background task
        immediately after approval. Only allowlisted actions are ever called.
        """
        proposal = self.proposals.get(proposal_id)
        if proposal is None or proposal["status"] != "approved":
            return

        # Belt-and-suspenders: re-check kill switch at execution time.
        if self.cfg.kill_switch:
            proposal["status"] = "denied"
            proposal["result"] = "kill_switch_active_at_execution"
            proposal["completed_at"] = iso(self._now())
            self._record_audit(
                proposal_id,
                "denied_at_execution",
                proposal["service"],
                proposal["action_id"],
                "kill switch was active when execution was attempted",
            )
            logger.warning("Execution denied by kill switch: %s", proposal_id)
            return

        # dry-run proposals are created with status "dry_run" and should never
        # reach execute(). This guard prevents accidental execution if mode changes.
        if self.cfg.dry_run:
            logger.warning(
                "execute() called for proposal %s but DRY_RUN=True; skipping.",
                proposal_id,
            )
            return

        proposal["status"] = "executing"
        proposal["started_at"] = iso(self._now())
        self._record_audit(
            proposal_id,
            "executing",
            proposal["service"],
            proposal["action_id"],
        )

        action_def = ACTION_REGISTRY[proposal["action_id"]]
        if action_def.get("kind") == "restart":
            success = await self.call_agent(action_def["target_service"])
        else:
            success = await self.call_action(
                action_def["target_service"],
                action_def["endpoint"],
                action_def["payload"],
            )

        if not success:
            proposal["status"] = "failed"
            proposal["result"] = "action_http_call_failed"
            proposal["completed_at"] = iso(self._now())
            self.cooldowns[proposal["action_id"]] = self._now()
            RC_ACTIONS.labels(proposal["service"], proposal["action_id"], "failed").inc()
            self._record_audit(
                proposal_id,
                "failed",
                proposal["service"],
                proposal["action_id"],
                "allowlisted action HTTP call did not succeed",
            )
            logger.warning("Action failed: %s", proposal_id)
            return

        self._record_audit(
            proposal_id,
            "action_called",
            proposal["service"],
            proposal["action_id"],
            "HTTP call succeeded; starting verification window",
        )

        # Verification window: poll Prometheus until the postcondition is met
        # or the window expires. Never claim success on the HTTP call result alone.
        deadline = self._now() + timedelta(seconds=self.cfg.verify_window_seconds)
        # succeeded: the postcondition held. failed: it was observed NOT to hold
        # for the whole window (F7). unknown: it could not be observed at all.
        result = "unknown"
        last_value: float | None = None
        last_alive: float | None = None
        while self._now() < deadline:
            await self._sleep(self.cfg.verify_poll_seconds)
            alive = await self.query_prometheus(action_def["liveness_query"])
            ratio = await self.query_prometheus(action_def["postcondition_query"])
            if alive is not None and alive != 1.0:
                # The target is observably down: the postcondition is false.
                value: float | None = alive
                ok = False
            else:
                value = ratio
                ok = ratio is not None and ratio == action_def["postcondition_target"]
            last_value = value
            last_alive = alive
            if value is not None:
                result = "failed"
                if ok:
                    result = "succeeded"
                    break

        proposal["status"] = result
        proposal["result"] = result
        proposal["completed_at"] = iso(self._now())
        proposal["verification_evidence"] = {
            "query": action_def["postcondition_query"],
            "liveness_query": action_def["liveness_query"],
            "target": action_def["postcondition_target"],
            "observed": last_value,
            "observed_liveness": last_alive,
            "window_seconds": self.cfg.verify_window_seconds,
        }
        self.cooldowns[proposal["action_id"]] = self._now()
        self._record_prediction(proposal, result)
        RC_ACTIONS.labels(proposal["service"], proposal["action_id"], result).inc()
        self._record_audit(
            proposal_id,
            result,
            proposal["service"],
            proposal["action_id"],
            f"postcondition observed={last_value} target={action_def['postcondition_target']}",
        )
        if result == "failed":
            self._set_hold(proposal["action_id"], proposal_id, proposal["service"])
        logger.info(
            "Action %s %s: proposal=%s",
            proposal["action_id"],
            result,
            proposal_id,
        )

    def _record_prediction(self, proposal: dict[str, Any], result: str) -> None:
        """Keep the twin's prediction beside what happened (slice 8.6). Records only; decides nothing.

        Measured seconds run from the start of execution to the end of verification, so they include
        the action call and the verification poll interval; the prediction counts from the action.
        """
        ranking = proposal.get("strategy")
        if not ranking or not proposal.get("started_at") or not proposal.get("completed_at"):
            return
        row = next((c for c in ranking["candidates"] if c.get("action_id") == proposal["action_id"]), None)
        if row is None:
            return
        measured = (datetime.fromisoformat(proposal["completed_at"].replace("Z", "+00:00"))
                    - datetime.fromisoformat(proposal["started_at"].replace("Z", "+00:00"))).total_seconds()
        predicted = row.get("predicted_recovery_seconds")
        proposal["prediction"] = {
            "strategy": row["strategy"],
            "predicted_restores_health": row["restores_health"],
            "predicted_recovery_seconds": predicted,
            "measured_seconds": round(measured, 1),
            "restored": result == "succeeded",
            "error_seconds": None if predicted is None else round(measured - predicted, 1),
            "calibration": ranking["calibration"]["version"],
        }
        if predicted is not None:
            RC_PREDICTED_SECONDS.labels(proposal["action_id"]).set(predicted)
        RC_MEASURED_SECONDS.labels(proposal["action_id"]).set(measured)

    # ------------------------------------------------------------------
    # Evaluation loop body
    # ------------------------------------------------------------------
    async def evaluate(self) -> None:
        """
        Read diagnoses from the analyzer, run policy checks, and create proposals.
        Also expires any stale approved proposals that were never executed.
        Raises RuntimeError if inputs are unavailable or unhealthy.
        """
        payload = await self.read_diagnoses()
        if payload.get("analyzer_status") != "healthy":
            self.healthy = False
            raise RuntimeError("Analyzer reports unhealthy status")

        self.healthy = True
        evaluated_at = self._now()
        self.last_successful_evaluation = iso(evaluated_at)

        for diagnosis in payload.get("active_diagnoses", []):
            allowed, reason, action_id = self._check_policy(diagnosis)
            if allowed and action_id:
                self._create_proposal(diagnosis, action_id)
                self._note_decision(diagnosis.get("service", "unknown"), "proposed", action_id, evaluated_at)
            else:
                service = diagnosis.get("service", "unknown")
                self._note_decision(service, "denied", reason, evaluated_at)
                RC_PROPOSALS_DENIED.labels(service, reason).inc()
                logger.debug("Proposal denied for %s: %s", service, reason)

        self._close_finished_dry_runs(payload.get("active_diagnoses", []))
        self._track_incidents(payload.get("active_diagnoses", []), evaluated_at)
        self._prune_proposals()

        # Expire proposals whose approval window has passed: unapproved pending
        # proposals (so they stop blocking the action, F2) and approved ones that
        # never started executing.
        for proposal in self.proposals.values():
            if proposal["status"] in ("pending", "approved") and proposal.get("expires_at"):
                expires = datetime.fromisoformat(
                    proposal["expires_at"].replace("Z", "+00:00")
                )
                if evaluated_at > expires:
                    was_pending = proposal["status"] == "pending"
                    proposal["status"] = "expired"
                    proposal["completed_at"] = iso(evaluated_at)
                    self._record_audit(
                        proposal["proposal_id"],
                        "expired",
                        proposal["service"],
                        proposal["action_id"],
                        "proposal expired without approval"
                        if was_pending
                        else "proposal expiry elapsed before execution could start",
                    )

    def _note_decision(self, service: str, outcome: str, detail: str, at: datetime) -> None:
        """Record a policy decision when it differs from the service's last one."""
        key = (outcome, detail)
        if self._last_decision.get(service) == key:
            return
        self._last_decision[service] = key
        self.decisions.append(
            {"service": service, "outcome": outcome, "detail": detail, "decided_at": iso(at)}
        )

    def _leading_action(self, diagnosis: dict[str, Any]) -> str | None:
        hypotheses = diagnosis.get("hypotheses") or []
        return self._action_for(hypotheses[0], diagnosis) if hypotheses else None

    def _close_finished_dry_runs(self, diagnoses: list[dict[str, Any]]) -> None:
        """Close dry-run proposals whose incident has ended (one proposal per incident)."""
        implied = {a for a in (self._leading_action(d) for d in diagnoses) if a}
        grace = DRY_RUN_CLOSE_AFTER_INTERVALS * self.cfg.evaluation_interval
        for proposal_id, proposal in self.proposals.items():
            if proposal["status"] != "dry_run":
                continue
            now_ = self._now()
            last_seen = self._last_seen.setdefault(proposal_id, now_)
            if proposal["action_id"] in implied:
                self._last_seen[proposal_id] = now_
            elif (now_ - last_seen).total_seconds() >= grace:
                proposal["status"] = "dry_run_resolved"
                proposal["completed_at"] = iso(self._now())
                self._record_audit(
                    proposal_id,
                    "dry_run_resolved",
                    proposal["service"],
                    proposal["action_id"],
                    "diagnosis no longer implicates this action",
                )

    def _prune_proposals(self) -> None:
        """Bound memory: drop the oldest finished proposals beyond the retention limit."""
        excess = len(self.proposals) - PROPOSAL_RETENTION
        if excess <= 0:
            return
        for proposal_id in [
            pid for pid, p in self.proposals.items() if p["status"] not in ACTIVE_STATUSES
        ][:excess]:
            del self.proposals[proposal_id]
            self._last_seen.pop(proposal_id, None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "controller_status": "healthy" if self.healthy else "unhealthy",
            **stamp(RULES_VERSION, self.cfg),
            "dry_run": self.cfg.dry_run,
            "kill_switch": self.cfg.kill_switch,
            "last_successful_evaluation": self.last_successful_evaluation,
            "proposals": list(self.proposals.values()),
        }


# ---------------------------------------------------------------------------
# Module-level singleton and background evaluation loop
# ---------------------------------------------------------------------------
controller = Controller()


async def evaluation_loop() -> None:
    RC_DRY_RUN_ACTIVE.set(1 if DRY_RUN else 0)
    RC_KILL_SWITCH_ACTIVE.set(1 if KILL_SWITCH else 0)
    while True:
        try:
            await controller.evaluate()
            RC_CONTROLLER_HEALTHY.set(1)
        except Exception:
            controller.healthy = False
            RC_CONTROLLER_HEALTHY.set(0)
            logger.exception("Recovery controller evaluation failed")
        await asyncio.sleep(EVALUATION_INTERVAL)


@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(evaluation_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await controller.close()


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Recovery Controller",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        status_code=200 if controller.healthy else 503,
        content={"service": "recovery-controller", **controller.snapshot()},
    )


@app.get("/proposals")
async def list_proposals() -> dict[str, Any]:
    return controller.snapshot()


@app.get("/proposals/{proposal_id}")
async def get_proposal(proposal_id: str) -> dict[str, Any]:
    proposal = controller.proposals.get(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return proposal


class ApproveRequest(BaseModel):
    approver: str | None = None


@app.post("/proposals/{proposal_id}/approve", dependencies=[Depends(require_admin)])
async def approve_proposal(proposal_id: str, request: ApproveRequest | None = None) -> dict[str, Any]:
    """
    Approve a pending proposal. Approval is bound to this specific proposal ID
    and the expiry set at creation time; stale approvals are rejected.
    Schedules execution immediately as a background task.
    """
    try:
        proposal = controller.approve(proposal_id, request.approver if request else None)
    except KeyError:
        raise HTTPException(status_code=404, detail="Proposal not found")
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    controller.spawn(controller.execute(proposal_id))
    return proposal


class KillSwitchRequest(BaseModel):
    enabled: bool


@app.get("/strategies")
async def strategies() -> dict[str, Any]:
    """The latest twin ranking per diagnosed service, plus what each strategy is."""
    return {
        "selection_enabled": controller.cfg.strategy_selection,
        **stamp(RULES_VERSION, controller.cfg),
        "latest": controller.rankings,
        "catalogue": {"fault_classes": list(FAULT_CLASSES), "candidates": {k: list(v) for k, v in CANDIDATES.items()}, "strategies": STRATEGY_DOCS},
    }


@app.get("/strategies/{fault_class}")
async def preview_strategies(fault_class: str, self_clears_in_seconds: float | None = None) -> dict[str, Any]:
    """What the twin would rank for a fault class right now. Read-only; proposes nothing."""
    if fault_class not in FAULT_CLASSES:
        raise HTTPException(status_code=404, detail="unknown fault class")
    available = {s for s in CANDIDATES[fault_class] if s != "restart" or controller.cfg.restart_enabled}
    return rank_strategies(
        fault_class, available=available, rate_per_second=controller.cfg.strategy_rate_per_second,
        horizon_seconds=controller.cfg.strategy_horizon_seconds, self_clears_in_seconds=self_clears_in_seconds,
    )


@app.get("/kill-switch")
async def get_kill_switch() -> dict[str, Any]:
    return {"kill_switch": controller.cfg.kill_switch}


@app.post("/kill-switch", dependencies=[Depends(require_admin)])
async def set_kill_switch(request: KillSwitchRequest) -> dict[str, Any]:
    """Engage or release the kill switch without a restart. Audited. Needs the admin token."""
    controller.set_kill_switch(request.enabled)
    return {"kill_switch": controller.cfg.kill_switch}


class ReleaseRequest(BaseModel):
    releaser: str | None = None


@app.get("/holds")
async def holds() -> dict[str, Any]:
    return controller.holds()


@app.post("/holds/{action_id}/release", dependencies=[Depends(require_admin)])
async def release_hold(action_id: str, request: ReleaseRequest | None = None) -> dict[str, Any]:
    """Release a hold set by a failed verification. Audited. Needs the admin token."""
    try:
        return controller.release_hold(action_id, request.releaser if request else None)
    except KeyError:
        raise HTTPException(status_code=404, detail="No hold for that action")
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))


@app.get("/decisions")
async def decisions() -> dict[str, Any]:
    return {"decisions": list(controller.decisions)}


@app.get("/audit")
async def audit_log() -> dict[str, Any]:
    return {
        "controller_status": "healthy" if controller.healthy else "unhealthy",
        "audit": list(controller.audit),
    }


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()
