from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable
from enum import Enum

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.types import ASGIApp


class FailureMode(str, Enum):
    unavailable = "unavailable"
    error = "error"
    slow = "slow"
    # Phase 8 slice 8.1: faults that are not about individual requests.
    crash = "crash"  # the process exits; only a restart brings it back
    cpu = "cpu"  # a background thread burns CPU
    memory = "memory"  # a background thread grows resident memory


# Modes that leave request handling alone and act on the process instead.
PROCESS_MODES = frozenset({FailureMode.crash, FailureMode.cpu, FailureMode.memory})
# Modes that hold a resource and therefore end by themselves after max_duration_seconds.
RESOURCE_MODES = frozenset({FailureMode.cpu, FailureMode.memory})

CRASH_DELAY_SECONDS = 0.5  # lets the HTTP response leave before the process exits
CPU_WINDOW_SECONDS = 0.1  # the burner works for intensity * window, then sleeps
MEMORY_STEP_MB = 10  # memory grows in steps, like a leak
MEMORY_STEP_SECONDS = 0.5


class FailureConfiguration(BaseModel):
    enabled: bool = False
    mode: FailureMode = FailureMode.unavailable
    delay_seconds: float = Field(default=5, ge=0, le=60)
    cpu_intensity: float = Field(default=0.8, ge=0.1, le=1.0)
    memory_mb: int = Field(default=200, ge=1, le=400)
    # A forgotten cpu or memory fault ends by itself; never longer than 15 minutes.
    max_duration_seconds: float = Field(default=300, gt=0, le=900)


class MitigationKind(str, Enum):
    """Bounded, reversible stabilisers (Phase 8, slice 8.4). None of them removes a fault."""

    none = "none"
    shed_load = "shed_load"  # refuse a fraction of requests quickly with 503
    throttle = "throttle"  # cap the work of a CPU fault to a quarter of its intensity
    fail_fast = "fail_fast"  # order-service only: answer 503 at once instead of calling dependencies


THROTTLE_FACTOR = 0.25


class MitigationConfiguration(BaseModel):
    kind: MitigationKind = MitigationKind.none
    shed_fraction: float = Field(default=0.5, ge=0.1, le=0.9)
    # A forgotten mitigation ends by itself; never longer than 10 minutes.
    max_duration_seconds: float = Field(default=120, gt=0, le=600)


class FailureController:
    """Keeps a service's local, deliberately injected failure state."""

    def __init__(self, service_name: str, exit_fn: Callable[[int], None] = os._exit) -> None:
        self.service_name = service_name
        self.configuration = FailureConfiguration()
        # Injectable so tests never kill the test process.
        self.exit_fn = exit_fn
        self._lock = threading.Lock()
        self._stop: threading.Event | None = None
        self._ballast: list[bytearray] = []
        self.mitigation = MitigationConfiguration()
        self._mitigation_started = 0.0
        self._shed_seen = 0
        self._shed_refused = 0

    # ---------------------------------------------------------- mitigation
    def set_mitigation(self, configuration: MitigationConfiguration) -> MitigationConfiguration:
        with self._lock:
            self.mitigation = configuration
            self._mitigation_started = time.monotonic()
            self._shed_seen = self._shed_refused = 0
        return configuration

    def active_mitigation(self) -> MitigationKind:
        """The mitigation in force; one that ran past its limit counts as none (and is cleared)."""
        if self.mitigation.kind is MitigationKind.none:
            return MitigationKind.none
        if time.monotonic() - self._mitigation_started >= self.mitigation.max_duration_seconds:
            self.mitigation = MitigationConfiguration()
            return MitigationKind.none
        return self.mitigation.kind

    def _shed_this_request(self) -> bool:
        """Deterministic: refuses exactly the configured fraction of requests, no randomness."""
        with self._lock:
            self._shed_seen += 1
            if self._shed_refused < self._shed_seen * self.mitigation.shed_fraction - 1e-9:
                self._shed_refused += 1
                return True
            return False

    @property
    def memory_held_bytes(self) -> int:
        return sum(len(chunk) for chunk in self._ballast)

    def configure(self, configuration: FailureConfiguration) -> FailureConfiguration:
        with self._lock:
            self._stop_resource_fault()
            self.configuration = configuration
            if configuration.enabled:
                if configuration.mode is FailureMode.crash:
                    timer = threading.Timer(CRASH_DELAY_SECONDS, self.exit_fn, args=(1,))
                    timer.daemon = True
                    timer.start()
                elif configuration.mode in RESOURCE_MODES:
                    self._start_resource_fault(configuration)
        return self.configuration

    def _stop_resource_fault(self) -> None:
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        self._ballast = []

    def _start_resource_fault(self, configuration: FailureConfiguration) -> None:
        stop = threading.Event()
        self._stop = stop
        if configuration.mode is FailureMode.cpu:
            target, args = self._burn_cpu, (stop, configuration)
        else:
            # The thread owns its list, so a cleared fault can never leave memory behind.
            ballast: list[bytearray] = []
            self._ballast = ballast
            target, args = self._grow_memory, (stop, configuration, ballast)
        threading.Thread(
            target=target, args=args, name=f"fault-{configuration.mode.value}", daemon=True
        ).start()

    def _expired(self, started: float, configuration: FailureConfiguration) -> bool:
        return time.monotonic() - started >= configuration.max_duration_seconds

    def _end_by_itself(self, stop: threading.Event) -> None:
        """Clear the fault when its time is up, unless it was already replaced."""
        with self._lock:
            if self._stop is stop:
                self._stop = None
                self._ballast = []
                self.configuration = FailureConfiguration()

    def _burn_cpu(self, stop: threading.Event, configuration: FailureConfiguration) -> None:
        started = time.monotonic()
        while not stop.is_set():
            if self._expired(started, configuration):
                self._end_by_itself(stop)
                return
            intensity = configuration.cpu_intensity
            if self.active_mitigation() is MitigationKind.throttle:
                intensity = max(0.02, intensity * THROTTLE_FACTOR)
            busy = intensity * CPU_WINDOW_SECONDS
            idle = CPU_WINDOW_SECONDS - busy
            until = time.perf_counter() + busy
            while time.perf_counter() < until:
                pass
            if idle > 0:
                stop.wait(idle)

    def _grow_memory(
        self, stop: threading.Event, configuration: FailureConfiguration, ballast: list[bytearray]
    ) -> None:
        started = time.monotonic()
        step = MEMORY_STEP_MB * 1024 * 1024
        target = configuration.memory_mb * 1024 * 1024
        held = 0
        while not stop.is_set():
            if self._expired(started, configuration):
                self._end_by_itself(stop)
                return
            if held < target:
                # Non-zero bytes, so the pages are really touched and count as resident.
                chunk = bytearray(b"\xaa") * min(step, target - held)
                ballast.append(chunk)
                held += len(chunk)
            stop.wait(MEMORY_STEP_SECONDS)

    async def intercept(self, request: Request, call_next: ASGIApp):
        path = request.url.path
        if (
            not path.startswith("/admin/")
            and path not in ("/metrics", "/health")
            and self.active_mitigation() is MitigationKind.shed_load
            and self._shed_this_request()
        ):
            return JSONResponse(
                status_code=503,
                content={"detail": "Load shed", "service": self.service_name},
            )
        if (
            request.url.path.startswith("/admin/")
            or request.url.path == "/metrics"
            or not self.configuration.enabled
            or self.configuration.mode in PROCESS_MODES
        ):
            return await call_next(request)

        if self.configuration.mode is FailureMode.slow:
            await asyncio.sleep(self.configuration.delay_seconds)
            return await call_next(request)

        status_code = 503 if self.configuration.mode is FailureMode.unavailable else 500
        return JSONResponse(
            status_code=status_code,
            content={
                "detail": f"Injected {self.configuration.mode.value} failure",
                "service": self.service_name,
            },
        )


def raise_dependency_failure(dependency: str, status_code: int) -> None:
    raise HTTPException(
        status_code=502,
        detail=f"{dependency} service failed with HTTP {status_code}",
    )


def mitigation_router(controller: FailureController) -> APIRouter:
    """GET and POST /admin/mitigation for one service. POST replaces the mitigation in force."""
    router = APIRouter()

    @router.get("/admin/mitigation", response_model=MitigationConfiguration)
    async def get_mitigation() -> MitigationConfiguration:
        controller.active_mitigation()  # drops an expired one
        return controller.mitigation

    @router.post("/admin/mitigation", response_model=MitigationConfiguration)
    async def post_mitigation(configuration: MitigationConfiguration) -> MitigationConfiguration:
        if configuration.kind is MitigationKind.fail_fast and controller.service_name != "order-service":
            raise HTTPException(status_code=422, detail="fail_fast applies to order-service only")
        return controller.set_mitigation(configuration)

    return router
