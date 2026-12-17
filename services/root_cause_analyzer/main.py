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

RULES_VERSION = "rca-rules.3"

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
DETECTOR_URL = os.getenv("DETECTOR_URL", "http://localhost:8004").rstrip("/")
# Learned detector (Phase 8, slice 8.3). Optional and best effort: empty means off, and an
# unreachable learned detector never makes the analyzer unhealthy (the rule detector is the baseline).
ML_DETECTOR_URL = os.getenv("ML_DETECTOR_URL", "").rstrip("/")
# Top contributing feature of a learned anomaly -> the resource cause it supports.
RESOURCE_FEATURES = {"cpu_cores": ("cpu_saturation", "CPU saturation"), "memory_mb": ("memory_pressure", "memory pressure")}
EVALUATION_INTERVAL = max(1, int(os.getenv("RCA_EVALUATION_INTERVAL_SECONDS", "10")))
REQUEST_TIMEOUT = max(1, float(os.getenv("RCA_REQUEST_TIMEOUT_SECONDS", "3")))
WINDOW = os.getenv("RCA_WINDOW", "2m")
# F12: a short window so a fresh failure is not diluted by healthy traffic from before it.
RECENT_WINDOW = os.getenv("RCA_RECENT_WINDOW", "15s")
MIN_DEPENDENCY_FAILURES = max(1, int(os.getenv("RCA_MIN_DEPENDENCY_FAILURES", "2")))
MIN_DEPENDENCY_REQUESTS = max(1, int(os.getenv("RCA_MIN_DEPENDENCY_REQUESTS", "2")))
DEPENDENCY_FAILURE_RATIO = min(1.0, max(0.0, float(os.getenv("RCA_DEPENDENCY_FAILURE_RATIO", "0.5"))))
DEPENDENCY_P95_THRESHOLD = max(0.01, float(os.getenv("RCA_DEPENDENCY_P95_THRESHOLD_SECONDS", "1.0")))
DEPENDENCIES = ("user-service", "payment-service")
SERVICES = ("user-service", "order-service", "payment-service")

ANALYZER_HEALTHY = Gauge("rca_analyzer_healthy", "Whether the root-cause analyzer can read its inputs.")
ANALYZER_QUERY_ERRORS = Counter("rca_analyzer_query_errors_total", "Failed detector or Prometheus reads.")
DIAGNOSES_ACTIVE = Gauge("rca_diagnoses_active", "Number of service diagnoses currently reported.")
HYPOTHESES_ACTIVE = Gauge("rca_hypotheses_active", "Number of ranked root-cause hypotheses currently reported.")
HYPOTHESIS_ACTIVE = Gauge(
    "rca_hypothesis_active",
    "Whether a bounded root-cause hypothesis is currently active.",
    ("service", "cause", "confidence", "rank"),
)
EVIDENCE_OBSERVED = Gauge(
    "rca_evidence_observed",
    "Latest numeric value for a bounded root-cause evidence signal.",
    ("service", "dependency", "signal"),
)


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class AnalyzerConfig:
    """Analyzer thresholds. Defaults match docker-compose.yml."""

    evaluation_interval: int = 10
    window: str = "2m"
    recent_window: str = "15s"
    min_dependency_failures: int = 2
    min_dependency_requests: int = 2
    dependency_failure_ratio: float = 0.5
    dependency_p95_threshold: float = 1.0

    @classmethod
    def from_globals(cls) -> "AnalyzerConfig":
        """Current module-level (environment-derived) settings."""
        return cls(
            evaluation_interval=EVALUATION_INTERVAL,
            window=WINDOW,
            recent_window=RECENT_WINDOW,
            min_dependency_failures=MIN_DEPENDENCY_FAILURES,
            min_dependency_requests=MIN_DEPENDENCY_REQUESTS,
            dependency_failure_ratio=DEPENDENCY_FAILURE_RATIO,
            dependency_p95_threshold=DEPENDENCY_P95_THRESHOLD,
        )


class Analyzer:
    def __init__(
        self, config: AnalyzerConfig | None = None, clock: Clock | None = None
    ) -> None:
        self._config = config
        self.clock = clock
        self.client = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
        self.healthy = False
        self.last_successful_evaluation: str | None = None
        self.diagnoses: list[dict[str, Any]] = []
        self.transitions: deque[dict[str, Any]] = deque(maxlen=100)
        self._signatures: dict[str, str] = {}

    @property
    def cfg(self) -> AnalyzerConfig:
        """Explicit config if given, else the live module-level settings."""
        return self._config if self._config is not None else AnalyzerConfig.from_globals()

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
            ANALYZER_QUERY_ERRORS.inc()
            raise RuntimeError(f"Prometheus query failed: {error}") from error

    async def read_ml_anomalies(self) -> list[dict[str, Any]]:
        """Active learned-detector anomalies, or [] when it is off or unreachable."""
        if not ML_DETECTOR_URL:
            return []
        try:
            response = await self.client.get(f"{ML_DETECTOR_URL}/anomalies")
            response.raise_for_status()
            return response.json().get("active", [])
        except (httpx.HTTPError, ValueError, KeyError):
            return []

    def make_resource_diagnosis(self, service: str, anomaly: dict[str, Any], feature: str) -> dict[str, Any]:
        """A diagnosis from a learned anomaly whose strongest feature is CPU or memory."""
        code, label = RESOURCE_FEATURES[feature]
        top = next((f for f in anomaly.get("top_features", []) if f.get("feature") == feature), {})
        return {
            "service": service,
            "status": "diagnosed",
            "related_anomaly_ids": [anomaly.get("id")],
            "updated_at": iso(self._now()),
            **stamp(RULES_VERSION, self.cfg),
            "hypotheses": [{
                "cause": f"{service} {label}",
                "cause_code": f"{code}:{service}",
                "rank": 1,
                "confidence": "medium",
                "explanation": f"The learned detector scored {service} as unusual and {feature} moved furthest from its healthy range. The rule detector does not see this signal, so this is one detector's evidence, not proof.",
                "evidence": [
                    {"signal": "learned anomaly score", "observed": anomaly.get("score"), "threshold": f">={anomaly.get('threshold')}", "window": "30s", "promql": "ml_anomaly_score", "observed_at": iso(self._now()), "dependency": "none", "unit": "score"},
                    {"signal": f"{feature} vs healthy", "observed": top.get("value"), "threshold": f"typical {top.get('typical')}", "window": "30s", "promql": feature, "observed_at": iso(self._now()), "dependency": "none", "unit": feature},
                ],
            }],
            "missing_evidence": ["Resource causes rest on the learned detector alone; no rule signal confirms them."],
        }

    async def read_anomalies(self) -> list[dict[str, Any]]:
        try:
            response = await self.client.get(f"{DETECTOR_URL}/anomalies")
            response.raise_for_status()
            payload = response.json()
            if payload.get("detector_status") != "healthy":
                ANALYZER_QUERY_ERRORS.inc()
                raise RuntimeError("Anomaly detector reports unhealthy")
            return payload.get("active", [])
        except (httpx.HTTPError, ValueError, KeyError) as error:
            ANALYZER_QUERY_ERRORS.inc()
            raise RuntimeError(f"Anomaly detector read failed: {error}") from error

    @staticmethod
    def numbers(results: list[dict[str, Any]], label: str) -> dict[str, float]:
        values: dict[str, float] = {}
        for result in results:
            metric = result.get("metric", {})
            sample = result.get("value", [None, None])
            try:
                name = metric.get(label)
                if name is not None:
                    values[name] = float(sample[1])
            except (TypeError, ValueError, IndexError):
                continue
        return values

    async def collect_signals(self) -> dict[str, Any]:
        cfg = self.cfg
        ups, totals, failures, latencies, totals_recent, failures_recent = await asyncio.gather(
            self.query('up{job=~"user-service|order-service|payment-service"}'),
            self.query(
                f'sum by (dependency) (increase(dependency_requests_total{{caller="order-service"}}[{cfg.window}]))'
            ),
            self.query(
                f'sum by (dependency) (increase(dependency_requests_total{{caller="order-service",outcome=~"http_error|timeout|connection_error"}}[{cfg.window}]))'
            ),
            self.query(
                f'histogram_quantile(0.95, sum by (le, dependency) (rate(dependency_request_duration_seconds_bucket{{caller="order-service"}}[{cfg.window}])))'
            ),
            self.query(
                f'sum by (dependency) (increase(dependency_requests_total{{caller="order-service"}}[{cfg.recent_window}]))'
            ),
            self.query(
                f'sum by (dependency) (increase(dependency_requests_total{{caller="order-service",outcome=~"http_error|timeout|connection_error"}}[{cfg.recent_window}]))'
            ),
        )
        return {
            "up": self.numbers(ups, "job"),
            "dependency_totals": self.numbers(totals, "dependency"),
            "dependency_failures": self.numbers(failures, "dependency"),
            "dependency_p95": self.numbers(latencies, "dependency"),
            "dependency_totals_recent": self.numbers(totals_recent, "dependency"),
            "dependency_failures_recent": self.numbers(failures_recent, "dependency"),
        }

    def evidence(
        self,
        signal: str,
        observed: Any,
        threshold: Any,
        query: str,
        dependency: str = "none",
        unit: str | None = None,
        window: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.cfg
        return {
            "signal": signal,
            "observed": observed,
            "threshold": threshold,
            "window": window or cfg.window,
            "promql": query,
            "observed_at": iso(self._now()),
            "dependency": dependency,
            "unit": unit,
        }

    def make_diagnosis(self, service: str, anomalies: list[dict[str, Any]], signals: dict[str, Any]) -> dict[str, Any]:
        cfg = self.cfg
        up = signals["up"]
        totals = signals["dependency_totals"]
        failures = signals["dependency_failures"]
        p95s = signals["dependency_p95"]
        # Recent-window signals are optional: absent means "no extra evidence".
        recent_totals = signals.get("dependency_totals_recent") or {}
        recent_failures = signals.get("dependency_failures_recent") or {}
        hypotheses: list[dict[str, Any]] = []
        missing: list[str] = []
        observed_dependencies = 0
        # Only hypotheses relevant to the service being diagnosed (F6): the order
        # service depends on both; a leaf service is only explained by its own
        # health and by how the order service saw calls to it.
        scope = DEPENDENCIES if service == "order-service" else tuple(d for d in DEPENDENCIES if d == service)
        for dependency in scope:
            target = up.get(dependency)
            total = totals.get(dependency)
            failed = failures.get(dependency, 0.0) if total is not None else None
            latency = p95s.get(dependency)
            if target is None:
                missing.append(f"No Prometheus target health sample for {dependency}.")
            if total is None or total < cfg.min_dependency_requests:
                missing.append(f"Insufficient {dependency} call traffic in {cfg.window} to assess its failure rate.")
                continue
            observed_dependencies += 1
            ratio = (failed or 0.0) / total
            down_evidence = target == 0 and (failed or 0.0) >= cfg.min_dependency_failures
            failure_evidence = (failed or 0.0) >= cfg.min_dependency_failures and ratio >= cfg.dependency_failure_ratio
            # F12: the 2 m ratio is still diluted by healthy pre-fault traffic for
            # the first ~20 s of a failure; a fresh burst of failures counts too.
            recent_total = recent_totals.get(dependency)
            recent_failed = recent_failures.get(dependency, 0.0) if recent_total is not None else None
            recent_failure_evidence = (
                recent_total is not None
                and recent_total >= cfg.min_dependency_requests
                and (recent_failed or 0.0) >= cfg.min_dependency_failures
                and (recent_failed or 0.0) / recent_total >= cfg.dependency_failure_ratio
            )
            slow_evidence = latency is not None and latency >= cfg.dependency_p95_threshold
            if down_evidence:
                hypotheses.append({
                    "cause": f"{dependency} is unavailable",
                    "cause_code": f"dependency_unavailable:{dependency}",
                    "rank": 1,
                    "confidence": "high",
                    "explanation": f"Order calls to {dependency} are failing while Prometheus reports its target down.",
                    "evidence": [
                        self.evidence("dependency target availability", target, 1, f'up{{job="{dependency}"}}', dependency),
                        self.evidence("failed dependency calls", round(failed or 0, 2), f">={cfg.min_dependency_failures}", f'sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}",outcome=~"http_error|timeout|connection_error"}}[{cfg.window}]))', dependency, "calls"),
                    ],
                })
            elif failure_evidence or recent_failure_evidence or slow_evidence:
                evidence = []
                if recent_failure_evidence:
                    evidence.append(self.evidence(
                        "dependency failure ratio (recent)", round((recent_failed or 0.0) / recent_total, 4),
                        f">={cfg.dependency_failure_ratio:.0%}",
                        f'sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}",outcome=~"http_error|timeout|connection_error"}}[{cfg.recent_window}])) / sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}"}}[{cfg.recent_window}]))',
                        dependency, "ratio", cfg.recent_window,
                    ))
                if failure_evidence:
                    evidence.extend([
                        self.evidence("dependency failure ratio", round(ratio, 4), f">={cfg.dependency_failure_ratio:.0%}", f'sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}",outcome=~"http_error|timeout|connection_error"}}[{cfg.window}])) / sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}"}}[{cfg.window}]))', dependency, "ratio"),
                        self.evidence("failed dependency calls", round(failed or 0, 2), f">={cfg.min_dependency_failures}", f'sum(increase(dependency_requests_total{{caller="order-service",dependency="{dependency}",outcome=~"http_error|timeout|connection_error"}}[{cfg.window}]))', dependency, "calls"),
                    ])
                if slow_evidence:
                    evidence.append(self.evidence("dependency p95 latency", round(latency, 4), f">={cfg.dependency_p95_threshold:.3f}s", f'histogram_quantile(0.95, sum by (le) (rate(dependency_request_duration_seconds_bucket{{caller="order-service",dependency="{dependency}"}}[{cfg.window}])))', dependency, "seconds"))
                if target is not None:
                    evidence.append(self.evidence("dependency target availability", target, "1 means scrape reachable", f'up{{job="{dependency}"}}', dependency))
                hypotheses.append({
                    "cause": f"{dependency} is failing or degraded",
                    "cause_code": f"dependency_degraded:{dependency}",
                    "rank": 1,
                    "confidence": "medium",
                    "explanation": f"Order-service telemetry shows elevated failures or latency on calls to {dependency}; this supports a dependency-side hypothesis but does not prove causality for individual requests.",
                    "evidence": evidence,
                })

        service_target = up.get(service)
        local_anomaly_types = {a.get("rule") for a in anomalies}
        if service_target == 0:
            hypotheses.append({
                "cause": f"{service} is unavailable",
                "cause_code": f"target_unavailable:{service}",
                "rank": 1,
                "confidence": "high",
                "explanation": "Prometheus reports the affected service target as unavailable.",
                "evidence": [self.evidence("service target availability", service_target, 1, f'up{{job="{service}"}}')],
            })
        elif service == "order-service" and local_anomaly_types.intersection({"elevated_error_rate", "elevated_latency"}) and not hypotheses:
            downstream_known_healthy = (
                all(up.get(dep) == 1 for dep in DEPENDENCIES)
                and observed_dependencies == len(DEPENDENCIES)
            )
            hypotheses.append({
                "cause": "order-service local behavior" if downstream_known_healthy else "insufficient evidence",
                "cause_code": "local_behavior:order-service" if downstream_known_healthy else "insufficient_evidence",
                "rank": 1,
                "confidence": "low",
                "explanation": "Order service is the leading low-confidence hypothesis because both dependencies are reachable and have enough normal call traffic." if downstream_known_healthy else "The order service has an active anomaly, but there is not enough dependency traffic and health evidence to localize its cause.",
                "evidence": [self.evidence("active service anomalies", [a.get("id") for a in anomalies], "active anomaly", "detector /anomalies")],
            })

        if not hypotheses:
            hypotheses.append({
                "cause": "insufficient evidence",
                "cause_code": "insufficient_evidence",
                "rank": 1,
                "confidence": "low",
                "explanation": "An anomaly is active, but available traffic and health signals do not distinguish a likely cause.",
                "evidence": [self.evidence("active service anomalies", [a.get("id") for a in anomalies], "active anomaly", "detector /anomalies")],
            })
            if observed_dependencies == len(scope) and not missing:
                missing.append("No dependency failure or latency signal crossed its configured threshold.")

        down_services = sorted(name for name, value in up.items() if value == 0)
        if len(down_services) > 1 and (service in down_services or service == "order-service"):
            hypotheses = [
                item for item in hypotheses
                if not item["cause"].endswith(" is unavailable")
            ]
            hypotheses.append({
                "cause": "multiple service targets unavailable",
                "cause_code": "multiple_targets_unavailable",
                "rank": 1,
                "confidence": "medium",
                "explanation": "Several services are unreachable at once; the shared cause is uncertain and needs operator review.",
                "evidence": [
                    self.evidence("unavailable service targets", down_services, "one or more targets unavailable", 'up{job=~"user-service|order-service|payment-service"}'),
                ],
            })
            missing.append("The current metrics cannot determine whether these failures share one underlying cause.")

        hypotheses.sort(key=lambda item: (item["rank"], {"high": 0, "medium": 1, "low": 2}[item["confidence"]]))
        for index, hypothesis in enumerate(hypotheses, start=1):
            hypothesis["rank"] = index
        return {
            "service": service,
            "status": "diagnosed" if hypotheses[0]["cause"] != "insufficient evidence" else "insufficient_evidence",
            "related_anomaly_ids": [a.get("id") for a in anomalies],
            "updated_at": iso(self._now()),
            **stamp(RULES_VERSION, cfg),
            "hypotheses": hypotheses,
            "missing_evidence": sorted(set(missing)),
        }

    async def evaluate(self) -> None:
        anomalies, signals, ml_anomalies = await asyncio.gather(self.read_anomalies(), self.collect_signals(), self.read_ml_anomalies())
        grouped: dict[str, list[dict[str, Any]]] = {}
        for anomaly in anomalies:
            service = anomaly.get("service")
            if service in SERVICES:
                grouped.setdefault(service, []).append(anomaly)
        diagnoses = [self.make_diagnosis(service, items, signals) for service, items in sorted(grouped.items())]
        # Resource causes: only for a service the rules say nothing about.
        for anomaly in ml_anomalies:
            service = anomaly.get("service")
            top = (anomaly.get("top_features") or [{}])[0].get("feature")
            if service in SERVICES and service not in grouped and top in RESOURCE_FEATURES and signals["up"].get(service) != 0:
                diagnoses.append(self.make_resource_diagnosis(service, anomaly, top))
        diagnoses.sort(key=lambda item: item["service"])
        current = {item["service"]: item for item in diagnoses}
        for service, diagnosis in current.items():
            signature = repr([(h["cause"], h["confidence"]) for h in diagnosis["hypotheses"]])
            if self._signatures.get(service) != signature:
                self.transitions.append({"service": service, "transitioned_at": iso(self._now()), "diagnosis": diagnosis})
            self._signatures[service] = signature
        for old_service in set(self._signatures) - set(current):
            self.transitions.append({"service": old_service, "transitioned_at": iso(self._now()), "status": "resolved"})
            self._signatures.pop(old_service, None)
        self.diagnoses = diagnoses
        self.last_successful_evaluation = iso(self._now())
        for metric in (HYPOTHESIS_ACTIVE, EVIDENCE_OBSERVED):
            for series in list(metric._metrics.values()):
                series.set(0)
        for diagnosis in diagnoses:
            service = diagnosis["service"]
            for hypothesis in diagnosis["hypotheses"]:
                HYPOTHESIS_ACTIVE.labels(
                    service,
                    hypothesis["cause"],
                    hypothesis["confidence"],
                    str(hypothesis["rank"]),
                ).set(1)
                for item in hypothesis["evidence"]:
                    observed = item.get("observed")
                    if isinstance(observed, (int, float)):
                        EVIDENCE_OBSERVED.labels(
                            service, item.get("dependency", "none"), item["signal"]
                        ).set(observed)
        DIAGNOSES_ACTIVE.set(len(diagnoses))
        HYPOTHESES_ACTIVE.set(sum(len(item["hypotheses"]) for item in diagnoses))

    def snapshot(self) -> dict[str, Any]:
        cfg = self.cfg
        return {
            "analyzer_status": "healthy" if self.healthy else "unhealthy",
            **stamp(RULES_VERSION, cfg),
            "diagnoses_stale": not self.healthy,
            "last_successful_evaluation": self.last_successful_evaluation,
            "window": cfg.window,
            "active_diagnoses": self.diagnoses,
            "recent_changes": list(self.transitions),
        }


analyzer = Analyzer()


async def evaluation_loop() -> None:
    while True:
        try:
            await analyzer.evaluate()
            analyzer.healthy = True
            ANALYZER_HEALTHY.set(1)
        except Exception:
            analyzer.healthy = False
            ANALYZER_HEALTHY.set(0)
            logger.exception("Root-cause analysis evaluation failed")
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
        await analyzer.close()


app = FastAPI(title="Root-Cause Analyzer", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(
        status_code=200 if analyzer.healthy else 503,
        content={"service": "root-cause-analyzer", **analyzer.snapshot()},
    )


@app.get("/diagnoses")
async def diagnoses() -> dict[str, Any]:
    return analyzer.snapshot()


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()
