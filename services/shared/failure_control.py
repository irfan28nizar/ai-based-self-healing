from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Callable
from enum import Enum

from fastapi import HTTPException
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
        busy = configuration.cpu_intensity * CPU_WINDOW_SECONDS
        idle = CPU_WINDOW_SECONDS - busy
        while not stop.is_set():
            if self._expired(started, configuration):
                self._end_by_itself(stop)
                return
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
        if (
            request.url.path.startswith("/admin/failure")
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
