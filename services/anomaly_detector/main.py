from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from dataclasses import dataclass
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge
from services.shared.clock import Clock
from services.shared.observability import metrics_response
from services.shared.versioning import stamp

RULES_VERSION = "detector-rules.1"

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
EVALUATION_INTERVAL = max(1, int(os.getenv("EVALUATION_INTERVAL_SECONDS", "10")))
PROMETHEUS_TIMEOUT = max(1, float(os.getenv("PROMETHEUS_TIMEOUT_SECONDS", "3")))
ALERT_FOR_SECONDS = max(0, int(os.getenv("ALERT_FOR_SECONDS", "20")))
RECOVERY_FOR_SECONDS = max(0, int(os.getenv("RECOVERY_FOR_SECONDS", "30")))
ERROR_RATIO_THRESHOLD = min(1.0, max(0.0, float(os.getenv("ERROR_RATIO_THRESHOLD", "0.25"))))
ERROR_MIN_REQUESTS = max(1, int(os.getenv("ERROR_MIN_REQUESTS", "3")))
LATENCY_P95_THRESHOLD_SECONDS = max(
    0.01, float(os.getenv("LATENCY_P95_THRESHOLD_SECONDS", "1.0"))
)
DEPENDENCY_ERROR_MIN_EVENTS = max(1, int(os.getenv("DEPENDENCY_ERROR_MIN_EVENTS", "2")))
SERVICES = ("user-service", "order-service", "payment-service")
WINDOW = "2m"
# A rule only stays triggered while its signal is still present in this short
# recent window, so a brief burst cannot hold an anomaly open for a whole
# WINDOW (F10) and a cleared fault stops triggering quickly (F11).
RECENT_WINDOW = os.getenv("RECENT_WINDOW", "15s")

ANOMALIES_ACTIVE = Gauge(
    "detector_anomalies_active",
    "Whether an anomaly is currently active for a rule and service.",
    ("rule", "service", "severity"),
)
DETECTOR_HEALTHY = Gauge(
    "detector_healthy", "Whether the detector can query Prometheus."
)
PROMETHEUS_QUERY_ERRORS = Counter(
    "detector_prometheus_query_errors_total",
    "Failed requests or responses from the Prometheus API.",
)

RULES = {
    "target_unavailable": "Prometheus cannot scrape this service target.",
    "elevated_error_rate": "The service 5xx response rate is elevated.",
    "elevated_latency": "The service p95 request latency is elevated.",
    "dependency_failures": "Order dependency failures are elevated.",
}
SEVERITY = {
    "target_unavailable": "critical",
    "elevated_error_rate": "warning",
    "elevated_latency": "warning",
    "dependency_failures": "warning",
}


def now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class DetectorConfig:
    """Detector thresholds. Defaults match docker-compose.yml."""

    evaluation_interval: int = 10
    alert_for_seconds: int = 20
    recovery_for_seconds: int = 30
    error_ratio_threshold: float = 0.25
    error_min_requests: int = 3
    latency_p95_threshold_seconds: float = 1.0
    dependency_error_min_events: int = 2
    window: str = "2m"
    recent_window: str = "15s"

    @classmethod
    def from_globals(cls) -> "DetectorConfig":
        """Current module-level (environment-derived) settings."""
        return cls(
            evaluation_interval=EVALUATION_INTERVAL,
            alert_for_seconds=ALERT_FOR_SECONDS,
            recovery_for_seconds=RECOVERY_FOR_SECONDS,
            error_ratio_threshold=ERROR_RATIO_THRESHOLD,
            error_min_requests=ERROR_MIN_REQUESTS,
            latency_p95_threshold_seconds=LATENCY_P95_THRESHOLD_SECONDS,
            dependency_error_min_events=DEPENDENCY_ERROR_MIN_EVENTS,
            window=WINDOW,
            recent_window=RECENT_WINDOW,
        )


def compute_checks(
    signals: dict[str, dict[str, float]], cfg: DetectorConfig
) -> dict[str, dict[str, tuple[bool, str]]]:
    """Pure decision step: turn collected signals into per-service rule checks."""
    up = signals["up"]
    errors = signals["errors"]
    totals = signals["totals"]
    latencies = signals["latencies"]
    dependencies = signals["dependencies"]
    # Recent-window signals gate each rule; absent means "do not gate".
    errors_recent = signals.get("errors_recent")
    latencies_recent = signals.get("latencies_recent")
    dependencies_recent = signals.get("dependencies_recent")
    recent = cfg.recent_window
    window = cfg.window
    checks: dict[str, dict[str, tuple[bool, str]]] = {service: {} for service in SERVICES}
    for service in SERVICES:
        checks[service]["target_unavailable"] = (
            up.get(service, 0.0) == 0,
            "Prometheus target is missing or `up` is 0.",
        )
        total = totals.get(service, 0.0)
        error_count = errors.get(service, 0.0)
        error_ratio = error_count / total if total > 0 else 0.0
        error_still_happening = errors_recent is None or errors_recent.get(service, 0.0) > 0
        checks[service]["elevated_error_rate"] = (
            total >= cfg.error_min_requests
            and error_ratio >= cfg.error_ratio_threshold
            and error_still_happening,
            f"5xx={error_count:.1f}, requests={total:.1f}, ratio={error_ratio:.0%}; threshold={cfg.error_ratio_threshold:.0%} with at least {cfg.error_min_requests} requests in {window}"
            + ("" if errors_recent is None else f"; 5xx in last {recent}={errors_recent.get(service, 0.0):.1f}")
            + ".",
        )
        latency = latencies.get(service, 0.0)
        latency_still_high = (
            latencies_recent is None
            or latencies_recent.get(service, 0.0) >= cfg.latency_p95_threshold_seconds
        )
        checks[service]["elevated_latency"] = (
            latency >= cfg.latency_p95_threshold_seconds and latency_still_high,
            f"p95={latency:.3f}s; threshold={cfg.latency_p95_threshold_seconds:.3f}s over {window}"
            + ("" if latencies_recent is None else f"; p95 over last {recent}={latencies_recent.get(service, 0.0):.3f}s")
            + ".",
        )

    dependency_count = dependencies.get("order-service", 0.0)
    dependency_still_failing = (
        dependencies_recent is None or dependencies_recent.get("order-service", 0.0) > 0
    )
    checks["order-service"]["dependency_failures"] = (
        dependency_count >= cfg.dependency_error_min_events and dependency_still_failing,
        f"dependency failures={dependency_count:.1f}; threshold={cfg.dependency_error_min_events} in {window}"
        + ("" if dependencies_recent is None else f"; failures in last {recent}={dependencies_recent.get('order-service', 0.0):.1f}")
        + ".",
    )
    return checks


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


class Detector:
    def __init__(
        self, config: DetectorConfig | None = None, clock: Clock | None = None
    ) -> None:
        self._config = config
        self.clock = clock
        self.client = httpx.AsyncClient(timeout=PROMETHEUS_TIMEOUT)
        self.states: dict[str, dict[str, Any]] = {}
        self.candidates: dict[str, datetime] = {}
        self.recoveries: dict[str, datetime] = {}
        self.transitions: deque[dict[str, Any]] = deque(maxlen=100)
        self.healthy = False
        for service in SERVICES:
            for rule in RULES:
                ANOMALIES_ACTIVE.labels(rule, service, SEVERITY[rule]).set(0)

    @property
    def cfg(self) -> DetectorConfig:
        """Explicit config if given, else the live module-level settings."""
        return self._config if self._config is not None else DetectorConfig.from_globals()

    def _now(self) -> datetime:
        return self.clock.now() if self.clock is not None else now()

    async def close(self) -> None:
        await self.client.aclose()

    async def query(self, expression: str) -> list[dict[str, Any]]:
        try:
            response = await self.client.get(
                f"{PROMETHEUS_URL}/api/v1/query", params={"query": expression}
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") != "success":
                raise ValueError("Prometheus returned a non-success query status")
            return payload["data"].get("result", [])
        except (httpx.HTTPError, ValueError, KeyError) as error:
            PROMETHEUS_QUERY_ERRORS.inc()
            raise RuntimeError(f"Prometheus query failed: {error}") from error

    @staticmethod
    def numeric_results(results: list[dict[str, Any]], label: str) -> dict[str, float]:
        values: dict[str, float] = {}
        for result in results:
            metric = result.get("metric", {})
            name = metric.get(label)
            sample = result.get("value", [None, None])
            try:
                if name is not None:
                    values[name] = float(sample[1])
            except (TypeError, ValueError, IndexError):
                continue
        return values

    async def collect_signals(self) -> dict[str, dict[str, float]]:
        """I/O step: run the PromQL queries and return numeric signals."""
        services_re = "|".join(SERVICES)
        window = self.cfg.window
        recent = self.cfg.recent_window
        up = self.numeric_results(
            await self.query(f'up{{job=~"{services_re}"}}'), "job"
        )
        errors = self.numeric_results(
            await self.query(
                f'sum by (service) (increase(http_requests_total{{service=~"{services_re}",status_code=~"5.."}}[{window}]))'
            ),
            "service",
        )
        totals = self.numeric_results(
            await self.query(
                f'sum by (service) (increase(http_requests_total{{service=~"{services_re}"}}[{window}]))'
            ),
            "service",
        )
        latencies = self.numeric_results(
            await self.query(
                f'histogram_quantile(0.95, sum by (le, service) (rate(http_request_duration_seconds_bucket{{service=~"{services_re}"}}[{window}])))'
            ),
            "service",
        )
        dependencies = self.numeric_results(
            await self.query(
                f'sum by (service) (increase(business_events_total{{service="order-service",event="order_creation",outcome=~"dependency_error|dependency_unavailable"}}[{window}]))'
            ),
            "service",
        )
        errors_recent = self.numeric_results(
            await self.query(
                f'sum by (service) (increase(http_requests_total{{service=~"{services_re}",status_code=~"5.."}}[{recent}]))'
            ),
            "service",
        )
        latencies_recent = self.numeric_results(
            await self.query(
                f'histogram_quantile(0.95, sum by (le, service) (rate(http_request_duration_seconds_bucket{{service=~"{services_re}"}}[{recent}])))'
            ),
            "service",
        )
        dependencies_recent = self.numeric_results(
            await self.query(
                f'sum by (service) (increase(business_events_total{{service="order-service",event="order_creation",outcome=~"dependency_error|dependency_unavailable"}}[{recent}]))'
            ),
            "service",
        )
        return {
            "up": up,
            "errors": errors,
            "totals": totals,
            "latencies": latencies,
            "dependencies": dependencies,
            "errors_recent": errors_recent,
            "latencies_recent": latencies_recent,
            "dependencies_recent": dependencies_recent,
        }

    async def evaluate(self) -> None:
        signals = await self.collect_signals()
        self.update_states(compute_checks(signals, self.cfg))

    def update_states(self, checks: dict[str, dict[str, tuple[bool, str]]]) -> None:
        timestamp = self._now()
        cfg = self.cfg
        for service, service_checks in checks.items():
            for rule, (triggered, explanation) in service_checks.items():
                key = f"{service}:{rule}"
                state = self.states.get(key)
                if triggered:
                    self.recoveries.pop(key, None)
                    self.candidates.setdefault(key, timestamp)
                    if state and state["status"] == "active":
                        state["last_seen"] = iso(timestamp)
                        state["explanation"] = explanation
                    elif (timestamp - self.candidates[key]).total_seconds() >= cfg.alert_for_seconds:
                        anomaly = {
                            "id": key,
                            "rule": rule,
                            "service": service,
                            "severity": SEVERITY[rule],
                            "status": "active",
                            "first_seen": iso(self.candidates[key]),
                            "last_seen": iso(timestamp),
                            "resolved_at": None,
                            "explanation": explanation,
                            **stamp(RULES_VERSION, cfg),
                        }
                        self.states[key] = anomaly
                        self.transitions.append({**anomaly, "transitioned_at": iso(timestamp)})
                        ANOMALIES_ACTIVE.labels(rule, service, SEVERITY[rule]).set(1)
                        logger.warning("Anomaly opened: %s", key)
                else:
                    self.candidates.pop(key, None)
                    if state and state["status"] == "active":
                        self.recoveries.setdefault(key, timestamp)
                        if (timestamp - self.recoveries[key]).total_seconds() >= cfg.recovery_for_seconds:
                            state["status"] = "resolved"
                            state["resolved_at"] = iso(timestamp)
                            state["last_seen"] = iso(timestamp)
                            self.transitions.append({**state, "transitioned_at": iso(timestamp)})
                            ANOMALIES_ACTIVE.labels(rule, service, SEVERITY[rule]).set(0)
                            self.recoveries.pop(key, None)
                            logger.info("Anomaly resolved: %s", key)

    def active(self) -> list[dict[str, Any]]:
        return [state.copy() for state in self.states.values() if state["status"] == "active"]


detector = Detector()


async def evaluation_loop() -> None:
    while True:
        try:
            await detector.evaluate()
            detector.healthy = True
            DETECTOR_HEALTHY.set(1)
        except Exception:
            detector.healthy = False
            DETECTOR_HEALTHY.set(0)
            logger.exception("Anomaly evaluation failed")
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
        await detector.close()


app = FastAPI(title="Anomaly Detector", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> JSONResponse:
    healthy = detector.healthy
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "service": "anomaly-detector",
            "status": "healthy" if healthy else "unhealthy",
            "prometheus_url": PROMETHEUS_URL,
            **stamp(RULES_VERSION, detector.cfg),
        },
    )


@app.get("/anomalies")
async def anomalies() -> dict[str, Any]:
    return {
        "detector_status": "healthy" if detector.healthy else "unhealthy",
        **stamp(RULES_VERSION, detector.cfg),
        "active": detector.active(),
        "recent_transitions": list(detector.transitions),
    }


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()

