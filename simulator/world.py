"""Tick-driven model of the user -> order -> payment graph.

Mirrors the live services' observable behaviour, not their code:

* Injected failures (``unavailable`` 503, ``error`` 500) are returned by
  middleware before routing, so they still count as 5xx in request metrics,
  and ``/metrics`` stays reachable, so ``up`` remains 1 (this is deliberate
  fidelity to the live system).
* Only ``target_down`` (container stopped) makes ``up`` 0 and makes calls fail
  with a connection error.
* The order service calls its dependencies sequentially; if an earlier call
  fails the later one is never made.
* Modelling assumption: when a caller times out on a slow callee, the callee
  records no request/latency sample for that call.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from simulator.metrics import MetricStore
from simulator.topology import Edge, Topology

INJECT_MODES = {"unavailable", "error", "slow"}
FAULT_ACTIONS = INJECT_MODES | {"clear", "target_down", "target_up"}
MONITORING_FAULTS = {"prometheus_down", "detector_down", "analyzer_down"}
SUCCESS_STATUS = {"get_user": "200", "create_payment": "201"}


@dataclass
class Fault:
    mode: str | None = None  # injected failure mode
    delay_seconds: float = 5.0  # live default for the slow mode
    target_down: bool = False


@dataclass
class World:
    topology: Topology
    traffic: list[tuple[int, float]] = field(default_factory=lambda: [(0, 1.0)])
    store: MetricStore = field(default_factory=MetricStore)

    def __post_init__(self) -> None:
        self.faults: dict[str, Fault] = {key: Fault() for key in self.topology.services}
        self.monitoring: dict[str, bool] = {kind: False for kind in MONITORING_FAULTS}
        self._accum = 0.0
        self.traffic = sorted(self.traffic)
        self.dropped_requests = 0  # client-visible failures with no server-side metrics
        self.requests_offered = 0

    # ------------------------------------------------------------- faults
    def apply_fault(self, service: str, mode: str, delay_seconds: float | None = None) -> None:
        if service not in self.faults:
            raise ValueError(f"unknown service {service!r}")
        if mode not in FAULT_ACTIONS:
            raise ValueError(f"unknown fault mode {mode!r}")
        fault = self.faults[service]
        if mode == "clear":
            fault.mode = None
        elif mode == "target_down":
            fault.target_down = True
        elif mode == "target_up":
            fault.target_down = False
        else:
            fault.mode = mode
            if delay_seconds is not None:
                fault.delay_seconds = float(delay_seconds)

    def apply_monitoring_fault(self, kind: str, active: bool) -> None:
        if kind not in MONITORING_FAULTS:
            raise ValueError(f"unknown monitoring fault {kind!r}")
        self.monitoring[kind] = bool(active)

    def admin_clear_failure(self, service: str) -> bool:
        """What ``POST /admin/failure {"enabled": false}`` does. False if unreachable."""
        fault = self.faults[service]
        if fault.target_down:
            return False
        fault.mode = None
        return True

    def agent_restart(self, service: str) -> bool:
        """What the recovery agent's container restart does: a fresh process.

        The process is back up and its injected failure state is gone. (Phase 8, 8.2;
        restart downtime is modelled with the action models in 8.4.)
        """
        fault = self.faults[service]
        fault.target_down = False
        fault.mode = None
        return True

    def up_by_job(self) -> dict[str, float]:
        return {
            self.topology.name_of(key): 0.0 if fault.target_down else 1.0
            for key, fault in self.faults.items()
        }

    # ------------------------------------------------------------ traffic
    def rate_at(self, t: int) -> float:
        rate = 0.0
        for at, value in self.traffic:
            if at <= t:
                rate = value
        return rate

    # --------------------------------------------------------------- tick
    def tick(self, t: int) -> None:
        """Advance simulated second ``t``: serve traffic, then scrape if due."""
        self._accum += self.rate_at(t)
        count = math.floor(self._accum + 1e-9)
        self._accum -= count
        for _ in range(count):
            self.requests_offered += 1
            self._order_request(t)
        if t % self.topology.scrape_interval_seconds == 0 and not self.monitoring["prometheus_down"]:
            self.store.scrape(t, self.up_by_job())

    # ------------------------------------------------------------ requests
    def _record_http(self, t: int, key: str, status: str, latency: float) -> None:
        name = self.topology.name_of(key)
        self.store.inc("http_requests_total", {"service": name, "status_code": status})
        self.store.observe("http_request_duration_seconds", {"service": name}, t, latency)

    def _order_request(self, t: int) -> None:
        spec = self.topology.services["order"]
        fault = self.faults["order"]
        if fault.target_down:
            self.dropped_requests += 1
            return
        if fault.mode in ("unavailable", "error"):
            self._record_http(t, "order", "503" if fault.mode == "unavailable" else "500", spec.baseline_latency_seconds)
            return
        latency = spec.baseline_latency_seconds
        if fault.mode == "slow":
            latency += fault.delay_seconds
        status = "201"
        order_name = self.topology.name_of("order")
        for edge in self.topology.edges_from("order"):
            outcome, duration = self._call(t, edge)
            latency += duration
            if outcome != "success":
                event = "dependency_error" if outcome == "http_error" else "dependency_unavailable"
                self.store.inc("business_events_total", {"service": order_name, "event": "order_creation", "outcome": event})
                status = "502"
                break
        else:
            self.store.inc("business_events_total", {"service": order_name, "event": "order_creation", "outcome": "confirmed"})
        self._record_http(t, "order", status, latency)

    def _call(self, t: int, edge: Edge) -> tuple[str, float]:
        callee = self.topology.services[edge.callee]
        fault = self.faults[edge.callee]
        outcome, duration = "success", callee.baseline_latency_seconds
        callee_status: str | None = SUCCESS_STATUS.get(edge.operation, "200")
        callee_latency = duration
        if fault.target_down:
            outcome, duration, callee_status = "connection_error", 0.0, None
        elif fault.mode in ("unavailable", "error"):
            outcome = "http_error"
            callee_status = "503" if fault.mode == "unavailable" else "500"
        elif fault.mode == "slow":
            total = callee.baseline_latency_seconds + fault.delay_seconds
            if total >= self.topology.client_timeout_seconds:
                outcome, duration, callee_status = "timeout", self.topology.client_timeout_seconds, None
            else:
                duration = callee_latency = total
        caller_name = self.topology.name_of(edge.caller)
        callee_name = callee.name
        self.store.inc(
            "dependency_requests_total",
            {"caller": caller_name, "dependency": callee_name, "operation": edge.operation, "outcome": outcome},
        )
        self.store.observe("dependency_request_duration_seconds", {"caller": caller_name, "dependency": callee_name}, t, duration)
        if callee_status is not None:
            self._record_http(t, edge.callee, callee_status, callee_latency)
            if edge.callee == "payment" and outcome == "success":
                self.store.inc("business_events_total", {"service": callee_name, "event": "payment_authorization", "outcome": "authorized"})
        return outcome, duration
