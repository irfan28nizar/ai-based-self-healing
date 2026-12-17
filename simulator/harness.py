"""Runs the REAL detector, analyzer and controller against the simulated world.

Only the world around them is replaced: Prometheus reads come from the
in-memory store, ``/admin/failure`` calls mutate the in-memory world, and time
is virtual. No component is given an HTTP path to anything.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import re
from typing import Any

from services.anomaly_detector import main as detector_module
from services.incident_recorder import main as recorder_module
from services.recovery_controller import main as controller_module
from services.root_cause_analyzer import main as analyzer_module
from simulator import BANNER
from simulator.clock import VirtualClock
from simulator.scenario import Scenario
from simulator.topology import load_topology
from simulator.world import World
from services.shared.versioning import stamp as versioning_stamp

# Evaluation phases within a 10-15 s cycle. Live components start independently;
# fixed offsets keep runs deterministic.
DETECTOR_OFFSET = 0
ANALYZER_OFFSET = 3
CONTROLLER_OFFSET = 7
RECORDER_OFFSET = 9  # the recorder polls after all three decision components
RECORDER_INTERVAL = 10

_UP_QUERY = re.compile(r'^up\{job="([a-z-]+)"\}$')

class SimulationError(RuntimeError):
    pass


def _override(config, overrides: dict[str, Any]):
    names = {f.name for f in dataclasses.fields(config)}
    unknown = set(overrides) - names
    if unknown:
        raise SimulationError(f"unknown config keys for {type(config).__name__}: {sorted(unknown)}")
    values = dict(overrides)
    if "allowed_confidence" in values:
        values["allowed_confidence"] = frozenset(values["allowed_confidence"])
    return dataclasses.replace(config, **values)


class Harness:
    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.topology = load_topology(scenario.topology)
        self.world = World(self.topology, traffic=list(scenario.traffic))
        self.clock = VirtualClock()
        self.events: list[dict[str, Any]] = []
        self._tasks: set[asyncio.Task] = set()
        self._ids = 0

        self.detector_cfg = _override(detector_module.DetectorConfig(), scenario.detector)
        self.analyzer_cfg = _override(analyzer_module.AnalyzerConfig(), scenario.analyzer)
        self.controller_cfg = _override(controller_module.ControllerConfig(), scenario.controller)

        self.detector = detector_module.Detector(self.detector_cfg, self.clock)
        self.analyzer = analyzer_module.Analyzer(self.analyzer_cfg, self.clock)
        self.controller = controller_module.Controller(self.controller_cfg, self.clock, id_factory=self._next_id)
        # The controller's postcondition queries, keyed by their exact text so
        # the twin evaluates precisely what the controller asks for.
        self._postcondition_queries = {
            controller_module.postcondition_query(spec.name): spec.name
            for spec in self.topology.services.values()
        }
        # Phase 7: the real incident recorder, reading the in-memory components.
        self.recorder = recorder_module.Recorder(
            recorder_module.RecorderConfig(db_path=":memory:"),
            self.clock,
            recorder_module.IncidentStore(":memory:"),
        )
        self._wire()

        self._active_anomalies: dict[str, dict] = {}
        self._diagnosis_signatures: dict[str, str] = {}
        self._proposal_status: dict[str, str] = {}
        self._last_denial: dict[str, str] = {}
        self._health: dict[str, bool | None] = {"detector": None, "analyzer": None, "controller": None}

    # ------------------------------------------------------------ plumbing
    def _next_id(self) -> str:
        self._ids += 1
        return f"sim-{self._ids:04d}"

    def _record(self, event_type: str, /, **fields: Any) -> None:
        self.events.append({"t": self.clock.t, "type": event_type, **fields})

    def _prometheus(self) -> "MetricStoreView":
        if self.world.monitoring["prometheus_down"]:
            raise RuntimeError("Prometheus query failed: simulated outage")
        return MetricStoreView(self.world)

    def _wire(self) -> None:
        harness = self

        async def detector_signals() -> dict[str, dict[str, float]]:
            return harness._prometheus().detector_signals(
                harness.detector_cfg.window, harness.detector_cfg.recent_window
            )

        async def analyzer_signals() -> dict[str, Any]:
            return harness._prometheus().analyzer_signals(harness.analyzer_cfg.window, harness.analyzer_cfg.recent_window)

        async def read_anomalies() -> list[dict[str, Any]]:
            if harness.world.monitoring["detector_down"]:
                raise RuntimeError("Anomaly detector read failed: simulated outage")
            if not harness.detector.healthy:
                raise RuntimeError("Anomaly detector reports unhealthy")
            return copy.deepcopy(harness.detector.active())

        async def read_diagnoses() -> dict[str, Any]:
            if harness.world.monitoring["analyzer_down"]:
                raise RuntimeError("Analyzer read failed: simulated outage")
            return copy.deepcopy(harness.analyzer.snapshot())

        async def query_prometheus(expression: str) -> float | None:
            if harness.world.monitoring["prometheus_down"]:
                return None
            match = _UP_QUERY.match(expression)
            if match:
                return harness.world.store.up().get(match.group(1))
            service = harness._postcondition_queries.get(expression)
            if service is None:
                raise SimulationError(f"simulator does not model PromQL {expression!r}")
            return harness._error_ratio(service)

        async def call_action(target_service: str, endpoint: str, payload: dict[str, Any]) -> bool:
            if endpoint != "/admin/failure" or payload != {"enabled": False}:
                raise SimulationError(f"simulated action adapter refuses {endpoint!r} {payload!r}")
            key = next((k for k, s in harness.topology.services.items() if s.name == target_service), None)
            if key is None:
                return False
            ok = harness.world.admin_clear_failure(key)
            harness._record("action_call", target=target_service, ok=ok)
            return ok

        async def call_agent(target_service: str) -> bool:
            key = next((k for k, s in harness.topology.services.items() if s.name == target_service), None)
            if key is None:
                return False
            ok = harness.world.agent_restart(key)
            harness._record("action_call", target=target_service, ok=ok, via="agent")
            return ok

        original_policy = self.controller._check_policy

        def check_policy(diagnosis: dict[str, Any]):
            allowed, reason, action_id = original_policy(diagnosis)
            service = diagnosis.get("service", "unknown")
            marker = "allowed" if allowed else re.sub(r"\d+", "N", reason)
            if harness._last_denial.get(service) != marker:
                harness._last_denial[service] = marker
                harness._record("policy", service=service, allowed=allowed, reason=reason, action_id=action_id)
            return allowed, reason, action_id

        # Recorder reads. Outages raise ValueError, which the recorder treats as
        # an unreadable source (the live path raises httpx errors instead).
        async def recorder_anomalies() -> dict[str, Any]:
            if harness.world.monitoring["detector_down"]:
                raise ValueError("simulated detector outage")
            return {
                "detector_status": "healthy" if harness.detector.healthy else "unhealthy",
                **versioning_stamp(detector_module.RULES_VERSION, harness.detector_cfg),
                "active": copy.deepcopy(harness.detector.active()),
                "recent_transitions": copy.deepcopy(list(harness.detector.transitions)),
            }

        async def recorder_diagnoses() -> dict[str, Any]:
            if harness.world.monitoring["analyzer_down"]:
                raise ValueError("simulated analyzer outage")
            return {
                "analyzer_status": "healthy" if harness.analyzer.healthy else "unhealthy",
                **versioning_stamp(analyzer_module.RULES_VERSION, harness.analyzer_cfg),
                "active_diagnoses": copy.deepcopy(harness.analyzer.diagnoses),
            }

        async def recorder_proposals() -> dict[str, Any]:
            return copy.deepcopy(harness.controller.snapshot())

        async def recorder_decisions() -> dict[str, Any]:
            return {"decisions": copy.deepcopy(list(harness.controller.decisions))}

        self.recorder.read_anomalies = recorder_anomalies
        self.recorder.read_diagnoses = recorder_diagnoses
        self.recorder.read_proposals = recorder_proposals
        self.recorder.read_decisions = recorder_decisions

        self.detector.collect_signals = detector_signals
        self.analyzer.collect_signals = analyzer_signals
        self.analyzer.read_anomalies = read_anomalies
        self.controller.read_diagnoses = read_diagnoses
        self.controller.query_prometheus = query_prometheus
        self.controller.call_action = call_action
        self.controller.call_agent = call_agent
        self.controller._check_policy = check_policy

    def _error_ratio(self, service: str) -> float | None:
        """5xx ratio over the postcondition window, only while the target is up.

        None (no sample) for no traffic, no series, or a target that is not up:
        absence of evidence is never recovery.
        """
        store = self.world.store
        if store.up().get(service) != 1.0:
            return None
        window = controller_module.POSTCONDITION_WINDOW
        total = store.increase_by("http_requests_total", "service", window).get(service, 0.0)
        if total <= 0:
            return None
        errors = store.increase_by(
            "http_requests_total", "service", window, {"status_code": lambda v: len(v) == 3 and v.startswith("5")}
        ).get(service, 0.0)
        return errors / total

    # ---------------------------------------------------------- evaluation
    async def _evaluate(self, name: str, component, down_flag: str | None = None) -> None:
        if down_flag and self.world.monitoring[down_flag]:
            return
        try:
            await component.evaluate()
            healthy = True
        except Exception as error:  # mirrors each service's evaluation_loop
            healthy = False
            self._last_error = f"{type(error).__name__}: {error}"
        component.healthy = healthy
        if self._health[name] != healthy:
            self._health[name] = healthy
            self._record("health", component=name, healthy=healthy)

    def _observe_state(self) -> None:
        active = {a["id"]: a for a in self.detector.active()}
        for key in sorted(set(active) - set(self._active_anomalies)):
            self._record("anomaly_opened", id=key, severity=active[key]["severity"], first_seen=active[key]["first_seen"])
        for key in sorted(set(self._active_anomalies) - set(active)):
            self._record("anomaly_resolved", id=key)
        self._active_anomalies = active

        for diagnosis in self.analyzer.diagnoses:
            lead = diagnosis["hypotheses"][0]
            signature = f'{diagnosis["status"]}|{lead["cause"]}|{lead["confidence"]}'
            if self._diagnosis_signatures.get(diagnosis["service"]) != signature:
                self._diagnosis_signatures[diagnosis["service"]] = signature
                self._record("diagnosis", service=diagnosis["service"], status=diagnosis["status"], cause=lead["cause"], confidence=lead["confidence"])
        current = {d["service"] for d in self.analyzer.diagnoses}
        for service in sorted(set(self._diagnosis_signatures) - current):
            del self._diagnosis_signatures[service]
            self._record("diagnosis_cleared", service=service)

        for pid, proposal in self.controller.proposals.items():
            if self._proposal_status.get(pid) != proposal["status"]:
                first = pid not in self._proposal_status
                self._proposal_status[pid] = proposal["status"]
                self._record("proposal_created" if first else "proposal_status", proposal_id=pid, action_id=proposal["action_id"], status=proposal["status"], result=proposal["result"])

    async def _drain(self) -> None:
        for _ in range(4):
            await asyncio.sleep(0)

    def _apply_controller_change(self, change) -> None:
        if change.kill_switch is not None:
            setter = getattr(self.controller, "set_kill_switch", None)
            if setter is None:
                # The live controller reads RC_KILL_SWITCH once at import (F5).
                self._record("runtime_change_unsupported", change="kill_switch", value=change.kill_switch)
            else:
                setter(change.kill_switch)
                self._record("controller_change", kill_switch=change.kill_switch)

    def _approve(self, approval) -> None:
        pending = [p for p in self.controller.proposals.values() if p["status"] == "pending"]
        if not pending:
            self._record("approval_skipped", reason="no pending proposal")
            return
        target = pending[0]
        try:
            self.controller.approve(target["proposal_id"])
        except ValueError as error:
            self._record("approval_rejected", proposal_id=target["proposal_id"], reason=str(error))
            return
        self._record("approved", proposal_id=target["proposal_id"])
        task = asyncio.get_running_loop().create_task(self.controller.execute(target["proposal_id"]))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ----------------------------------------------------------------- run
    async def run(self) -> dict[str, Any]:
        sc = self.scenario
        try:
            for t in range(sc.duration_seconds + 1):
                due_sleepers = self.clock.advance_to(t)
                for fault in sc.faults:
                    if fault.at == t:
                        self.world.apply_fault(fault.service, fault.mode, fault.delay_seconds)
                        self._record("fault", service=fault.service, mode=fault.mode)
                for change in sc.controller_changes:
                    if change.at == t:
                        self._apply_controller_change(change)
                for mon in sc.monitoring_faults:
                    if mon.at == t:
                        self.world.apply_monitoring_fault(mon.kind, mon.active)
                        self._record("monitoring_fault", kind=mon.kind, active=mon.active)
                for future in due_sleepers:
                    if not future.done():
                        future.set_result(None)
                self.world.tick(t)
                await self._drain()
                if t % self.detector_cfg.evaluation_interval == DETECTOR_OFFSET % self.detector_cfg.evaluation_interval:
                    await self._evaluate("detector", self.detector, "detector_down")
                if t % self.analyzer_cfg.evaluation_interval == ANALYZER_OFFSET % self.analyzer_cfg.evaluation_interval:
                    await self._evaluate("analyzer", self.analyzer, "analyzer_down")
                if t % self.controller_cfg.evaluation_interval == CONTROLLER_OFFSET % self.controller_cfg.evaluation_interval:
                    await self._evaluate("controller", self.controller)
                for approval in sc.approvals:
                    if approval.at == t:
                        self._approve(approval)
                await self._drain()
                if t % RECORDER_INTERVAL == RECORDER_OFFSET:
                    await self.recorder.poll()
                self._observe_state()
        finally:
            unfinished = sorted(p["proposal_id"] for p in self.controller.proposals.values() if p["status"] in ("approved", "executing"))
            self.clock.cancel_all()
            for task in list(self._tasks):
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await self.detector.close()
            await self.analyzer.close()
            await self.controller.close()
        incidents = sorted(self.recorder.store.list(limit=500), key=lambda i: i["seq"])
        await self.recorder.close()
        result = self._result(unfinished)
        result["incidents"] = incidents
        return result

    def _result(self, unfinished: list[str]) -> dict[str, Any]:
        return {
            "simulated": True,
            "banner": BANNER,
            "scenario": self.scenario.name,
            "topology": self.topology.version,
            "duration_seconds": self.scenario.duration_seconds,
            "config": {
                "detector": dataclasses.asdict(self.detector_cfg),
                "analyzer": dataclasses.asdict(self.analyzer_cfg),
                "controller": {**dataclasses.asdict(self.controller_cfg), "allowed_confidence": sorted(self.controller_cfg.allowed_confidence)},
            },
            "events": self.events,
            "final": {
                "active_anomalies": sorted(self._active_anomalies),
                "proposals": [copy.deepcopy(p) for p in self.controller.proposals.values()],
                "audit": list(self.controller.audit),
                "unfinished_proposals": unfinished,
                "requests_offered": self.world.requests_offered,
            },
        }


class MetricStoreView:
    """What Prometheus would return for the exact queries the real code issues."""

    def __init__(self, world: World) -> None:
        self.store = world.store

    def detector_signals(self, window: str, recent: str) -> dict[str, dict[str, float]]:
        s = self.store
        is_5xx = {"status_code": lambda v: len(v) == 3 and v.startswith("5")}
        dependency_outcomes = {"service": "order-service", "event": "order_creation", "outcome": {"dependency_error", "dependency_unavailable"}}
        return {
            "errors_recent": s.increase_by("http_requests_total", "service", recent, is_5xx),
            "latencies_recent": s.p95_by("http_request_duration_seconds", "service", recent),
            "dependencies_recent": s.increase_by("business_events_total", "service", recent, dependency_outcomes),
            "up": s.up(),
            "errors": s.increase_by("http_requests_total", "service", window, {"status_code": lambda v: len(v) == 3 and v.startswith("5")}),
            "totals": s.increase_by("http_requests_total", "service", window),
            "latencies": s.p95_by("http_request_duration_seconds", "service", window),
            "dependencies": s.increase_by(
                "business_events_total", "service", window,
                {"service": "order-service", "event": "order_creation", "outcome": {"dependency_error", "dependency_unavailable"}},
            ),
        }

    def analyzer_signals(self, window: str, recent: str) -> dict[str, Any]:
        s = self.store
        caller = {"caller": "order-service"}
        return {
            "up": s.up(),
            "dependency_totals": s.increase_by("dependency_requests_total", "dependency", window, caller),
            "dependency_failures": s.increase_by(
                "dependency_requests_total", "dependency", window,
                {**caller, "outcome": {"http_error", "timeout", "connection_error"}},
            ),
            "dependency_p95": s.p95_by("dependency_request_duration_seconds", "dependency", window, caller),
            "dependency_totals_recent": s.increase_by("dependency_requests_total", "dependency", recent, caller),
            "dependency_failures_recent": s.increase_by(
                "dependency_requests_total", "dependency", recent,
                {**caller, "outcome": {"http_error", "timeout", "connection_error"}},
            ),
        }


def run_scenario(scenario: Scenario) -> dict[str, Any]:
    import logging

    # The real components log every transition; keep simulator output readable.
    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(Harness(scenario).run())
    finally:
        logging.disable(logging.NOTSET)
