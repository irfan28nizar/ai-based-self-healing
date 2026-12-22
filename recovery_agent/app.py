"""Host-side recovery agent (MASTER_ROADMAP.md section 5A, decision D21).

What it can do:   POST /restart/{service} for exactly user-service, order-service
                  or payment-service. Nothing else.
What it needs:    the admin token (Authorization: Bearer ...). Without ADMIN_TOKEN it
                  refuses everything.
What limits it:   at most one restart per service per AGENT_MIN_INTERVAL_SECONDS, and a
                  kill-switch file that, while it exists, blocks every restart.
What it records:  one JSON line per request, accepted or refused, in the audit file.

The command is a fixed argument list (no shell, no text from the request). The service
name is checked against the allowlist before the list is built.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from services.shared.auth import check_admin_token

ALLOWED_SERVICES = ("user-service", "order-service", "payment-service")
STOP_GRACE_SECONDS = "10"  # `docker compose restart -t`: wait this long before killing

REPO_ROOT = Path(__file__).resolve().parent.parent


class AgentConfig(BaseModel):
    compose_file: str = str(REPO_ROOT / "docker-compose.yml")
    min_interval_seconds: float = 30.0
    restart_timeout_seconds: float = 90.0
    kill_file: str = str(REPO_ROOT / ".recovery_agent_kill")
    audit_file: str = str(REPO_ROOT / "recovery_agent_audit.log")
    docker: str = ""

    @classmethod
    def from_env(cls) -> "AgentConfig":
        defaults = cls()
        return cls(
            compose_file=os.getenv("AGENT_COMPOSE_FILE", defaults.compose_file),
            min_interval_seconds=float(os.getenv("AGENT_MIN_INTERVAL_SECONDS", defaults.min_interval_seconds)),
            restart_timeout_seconds=float(os.getenv("AGENT_RESTART_TIMEOUT_SECONDS", defaults.restart_timeout_seconds)),
            kill_file=os.getenv("AGENT_KILL_FILE", defaults.kill_file),
            audit_file=os.getenv("AGENT_AUDIT_FILE", defaults.audit_file),
            docker=os.getenv("AGENT_DOCKER", "") or shutil.which("docker") or "docker",
        )


def build_command(config: AgentConfig, service: str) -> list[str]:
    """The one command this agent can run. Raises ValueError for any other service."""
    if service not in ALLOWED_SERVICES:
        raise ValueError(f"service {service!r} is not on the allowlist")
    return [config.docker or "docker", "compose", "-f", config.compose_file, "restart", "-t", STOP_GRACE_SECONDS, service]


Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


def run_command(command: list[str], timeout: float) -> "subprocess.CompletedProcess[str]":
    # shell is never used; command is a list built by build_command.
    # `docker compose` reads the whole compose file even to restart one container, and the file requires
    # a Grafana password to be set. The restart does not use it, so a placeholder keeps the agent working
    # from any shell; it is not a secret and is never passed on to a container by a restart.
    env = {**os.environ, "GRAFANA_ADMIN_PASSWORD": os.environ.get("GRAFANA_ADMIN_PASSWORD") or "unused-by-restart"}
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False, env=env)


class KillRequest(BaseModel):
    enabled: bool


def create_app(
    config: AgentConfig | None = None,
    runner: Runner = run_command,
    monotonic: Callable[[], float] = time.monotonic,
) -> FastAPI:
    config = config or AgentConfig.from_env()
    app = FastAPI(title="Recovery Agent", version="0.1.0")
    last_restart: dict[str, float] = {}
    lock = asyncio.Lock()

    def audit(event: str, service: str | None, outcome: str, request: Request | None, detail: str = "") -> None:
        record = {
            "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "event": event,
            "service": service,
            "outcome": outcome,
            "client": request.client.host if request and request.client else None,
            "detail": detail[:300],
        }
        with open(config.audit_file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def authorize(request: Request, event: str, service: str | None) -> None:
        try:
            check_admin_token(request.headers.get("authorization"))
        except HTTPException as error:
            audit(event, service, f"refused_{error.status_code}", request)
            raise

    def kill_switch_engaged() -> bool:
        return os.path.exists(config.kill_file)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "kill_switch": kill_switch_engaged(), "allowed_services": list(ALLOWED_SERVICES)}

    @app.post("/kill-switch")
    async def set_kill_switch(body: KillRequest, request: Request) -> dict[str, Any]:
        authorize(request, "kill_switch", None)
        if body.enabled:
            Path(config.kill_file).touch()
        elif kill_switch_engaged():
            os.remove(config.kill_file)
        audit("kill_switch", None, "engaged" if body.enabled else "released", request)
        return {"kill_switch": kill_switch_engaged()}

    @app.post("/restart/{service}")
    async def restart(service: str, request: Request) -> JSONResponse:
        authorize(request, "restart", service if service in ALLOWED_SERVICES else None)
        try:
            command = build_command(config, service)
        except ValueError:
            audit("restart", None, "refused_not_allowed", request, f"requested {service[:40]!r}")
            raise HTTPException(status_code=404, detail="service is not on the allowlist")
        if kill_switch_engaged():
            audit("restart", service, "refused_kill_switch", request)
            raise HTTPException(status_code=403, detail="recovery agent kill switch is engaged")
        async with lock:
            now = monotonic()
            previous = last_restart.get(service)
            if previous is not None and now - previous < config.min_interval_seconds:
                wait = int(config.min_interval_seconds - (now - previous)) + 1
                audit("restart", service, "refused_rate_limited", request)
                raise HTTPException(status_code=429, detail=f"{service} was restarted recently; retry in {wait}s")
            last_restart[service] = now
        audit("restart", service, "started", request)
        try:
            completed = await asyncio.to_thread(runner, command, config.restart_timeout_seconds)
        except subprocess.TimeoutExpired:
            audit("restart", service, "timeout", request)
            return JSONResponse(status_code=504, content={"service": service, "result": "timeout"})
        except OSError as error:
            audit("restart", service, "error", request, str(error))
            return JSONResponse(status_code=502, content={"service": service, "result": "failed"})
        if completed.returncode != 0:
            audit("restart", service, "failed", request, (completed.stderr or "")[-300:])
            return JSONResponse(status_code=502, content={"service": service, "result": "failed", "returncode": completed.returncode})
        audit("restart", service, "restarted", request)
        return JSONResponse(content={"service": service, "result": "restarted"})

    return app
