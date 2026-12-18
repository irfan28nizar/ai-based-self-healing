"""Learned anomaly detector (Phase 8, slice 8.3, decision D20).

Scores each service's behaviour with its Isolation Forest and raises an anomaly when the
score stays above the calibrated threshold, with the same debounce as the rule detector
(20 s to open, 30 s to resolve). It runs beside the rule detector, never instead of it,
and it only reports: it cannot propose, approve or execute anything.

Anomalies use the rule detector's shape, tagged ``source: isolation_forest`` and carrying the
score, the threshold and the features that deviate most from healthy. The analyzer and the
recorder do not read them yet (slice 8.4 adds the CPU and memory causes the analyzer needs).
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge

from ml.features import FEATURE_NAMES, RESOURCE_SUFFIX, SERVICES, expressions, pick, to_vector, units
from ml.model import MODEL_VERSION, ModelError, anomaly_scores, explain, load_bundle
from services.shared.clock import Clock
from services.shared.observability import metrics_response
from services.shared.versioning import stamp

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
EVALUATION_INTERVAL = max(1, int(os.getenv("EVALUATION_INTERVAL_SECONDS", "10")))
PROMETHEUS_TIMEOUT = max(1, float(os.getenv("PROMETHEUS_TIMEOUT_SECONDS", "3")))
ALERT_FOR_SECONDS = max(0, int(os.getenv("ALERT_FOR_SECONDS", "20")))
RECOVERY_FOR_SECONDS = max(0, int(os.getenv("RECOVERY_FOR_SECONDS", "30")))
MODEL_DIR = Path(os.getenv("ML_MODEL_DIR", str(Path(__file__).resolve().parents[2] / "ml" / "models" / MODEL_VERSION)))
RULE = "isolation_forest"
SEVERITY = "warning"
ENVELOPE_FEATURES = ("memory_mb",)
ENVELOPE_FACTOR = 1.5

ML_SCORE = Gauge("ml_anomaly_score", "Latest Isolation Forest anomaly score (higher is more unusual).", ("service",))
ML_THRESHOLD = Gauge("ml_anomaly_threshold", "Calibrated score above which a window counts as anomalous.", ("service",))
ML_ACTIVE = Gauge("ml_anomaly_active", "Whether a learned-detector anomaly is currently active.", ("service",))
ML_HEALTHY = Gauge("ml_detector_healthy", "Whether the model is loaded and Prometheus is reachable.")
ML_QUERY_ERRORS = Counter("ml_detector_prometheus_query_errors_total", "Failed Prometheus requests.")
ML_MODEL_INFO = Gauge("ml_model_info", "The loaded model version (always 1).", ("version",))


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class MlConfig:
    evaluation_interval: int = 10
    alert_for_seconds: int = 20
    recovery_for_seconds: int = 30
    model_version: str = MODEL_VERSION

    @classmethod
    def from_globals(cls) -> "MlConfig":
        return cls(EVALUATION_INTERVAL, ALERT_FOR_SECONDS, RECOVERY_FOR_SECONDS, MODEL_VERSION)


class MlDetector:
    def __init__(
        self,
        models: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        config: MlConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.models = models or {}
        self.metadata = metadata or {}
        self._config = config
        self.clock = clock
        self.client = httpx.AsyncClient(timeout=PROMETHEUS_TIMEOUT)
        self.states: dict[str, dict[str, Any]] = {}
        self.candidates: dict[str, datetime] = {}
        self.recoveries: dict[str, datetime] = {}
        self.transitions: deque[dict[str, Any]] = deque(maxlen=100)
        self.latest: dict[str, dict[str, Any]] = {}
        self.healthy = False
        self.load_error: str | None = None
        for service in SERVICES:
            ML_ACTIVE.labels(service).set(0)

    @property
    def cfg(self) -> MlConfig:
        return self._config if self._config is not None else MlConfig.from_globals()

    def _now(self) -> datetime:
        return self.clock.now() if self.clock is not None else now()

    async def close(self) -> None:
        await self.client.aclose()

    # ---------------------------------------------------------------- I/O
    async def query_value(self, expression: str) -> float | None:
        try:
            response = await self.client.get(f"{PROMETHEUS_URL}/api/v1/query", params={"query": expression})
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") != "success":
                raise ValueError("non-success query status")
            result = payload["data"].get("result", [])
        except (httpx.HTTPError, ValueError, KeyError) as error:
            ML_QUERY_ERRORS.inc()
            raise RuntimeError(f"Prometheus query failed: {error}") from error
        if not result:
            return None  # a missing series is filled with 0 by ml.features.clean
        try:
            return float(result[0]["value"][1])
        except (TypeError, ValueError, IndexError):
            return None

    async def collect_features(self) -> dict[str, dict[str, float | None]]:
        """Current feature values per service. Raises RuntimeError if Prometheus is unreadable."""

        async def one(service: str) -> dict[str, float | None]:
            exprs = expressions(service)
            values = await asyncio.gather(*(self.query_value(exprs[name]) for name in FEATURE_NAMES))
            return dict(zip(FEATURE_NAMES, values))

        results = await asyncio.gather(*(one(service) for service in SERVICES))
        return dict(zip(SERVICES, results))

    # ------------------------------------------------------------ decision
    def score(self, service: str, values: dict[str, Any]) -> dict[str, Any]:
        """Score one service with each of its forests; it is anomalous if any forest breaches.

        The result reports the forest that is furthest over its own threshold (or, if none is, the
        one closest to it), so score, threshold and top features always belong together.
        """
        vector = to_vector(values)
        best: dict[str, Any] | None = None
        for unit in units(service):
            if unit not in self.models:
                continue
            info = self.metadata["services"][unit]
            names = info["features_used"]
            used = pick(names, vector)
            score = float(anomaly_scores(self.models[unit], used)[0])
            margin = score - info["threshold"]
            if best is None or margin > best["margin"]:
                best = {
                    "margin": margin, "score": round(score, 4), "threshold": info["threshold"],
                    "breached": margin > 0, "group": "resource" if unit.endswith("#resource") else "all",
                    "top_features": explain(used, info["feature_stats"], names),
                }
        if best is None:
            raise RuntimeError(f"no model for {service}")
        envelope = self.envelope_breach(service, vector)
        if envelope and not best["breached"]:
            best.update(breached=True, group="envelope", top_features=envelope)
        return {
            "service": service, "score": best["score"], "threshold": best["threshold"], "breached": best["breached"],
            "group": best["group"], "features": dict(zip(FEATURE_NAMES, (round(v, 4) for v in vector))),
            "top_features": best["top_features"],
        }

    def envelope_breach(self, service: str, vector: list[float]) -> list[dict[str, Any]] | None:
        """Memory and CPU far above anything seen in healthy training data.

        An Isolation Forest scores a point outside the healthy range no higher than the edge of it,
        so a memory leak can look "normal" to the forest. This check uses the healthy range the model
        was trained on (stored in its metadata): a value above ENVELOPE_FACTOR times the healthy
        maximum is anomalous. Only the upper side is checked, so an idle or freshly started service
        is not flagged.
        """
        info = self.metadata["services"].get(f"{service}{RESOURCE_SUFFIX}")
        if not info:
            return None
        names = info["features_used"]
        used = pick(names, vector)
        found = []
        stats = info["feature_stats"]
        for i, (name, value, high) in enumerate(zip(names, used, info["feature_range"]["max"])):
            if name in ENVELOPE_FEATURES and high > 0 and value > high * ENVELOPE_FACTOR:
                found.append({"feature": name, "value": round(float(value), 4), "typical": round(float(stats["median"][i]), 4),
                              "deviation": round(float((value - stats["median"][i]) / stats["scale"][i]), 1)})
        return found or None

    async def evaluate(self) -> None:
        if not self.models:
            raise RuntimeError(self.load_error or "no model loaded")
        features = await self.collect_features()
        self.update_states({service: self.score(service, features[service]) for service in SERVICES})

    def update_states(self, scored: dict[str, dict[str, Any]]) -> None:
        timestamp = self._now()
        cfg = self.cfg
        for service, result in scored.items():
            self.latest[service] = {**result, "evaluated_at": iso(timestamp)}
            ML_SCORE.labels(service).set(result["score"])
            ML_THRESHOLD.labels(service).set(result["threshold"])
            key = f"{service}:{RULE}"
            state = self.states.get(key)
            if result["breached"]:
                self.recoveries.pop(key, None)
                self.candidates.setdefault(key, timestamp)
                if state and state["status"] == "active":
                    state.update(last_seen=iso(timestamp), explanation=self._explanation(result), score=result["score"], top_features=result["top_features"], group=result.get("group", "all"))
                elif (timestamp - self.candidates[key]).total_seconds() >= cfg.alert_for_seconds:
                    anomaly = {
                        "id": key,
                        "rule": RULE,
                        "service": service,
                        "severity": SEVERITY,
                        "status": "active",
                        "first_seen": iso(self.candidates[key]),
                        "last_seen": iso(timestamp),
                        "resolved_at": None,
                        "explanation": self._explanation(result),
                        "source": RULE,
                        "score": result["score"],
                        "threshold": result["threshold"],
                        "top_features": result["top_features"],
                        "group": result.get("group", "all"),
                        **stamp(cfg.model_version, cfg),
                    }
                    self.states[key] = anomaly
                    self.transitions.append({**anomaly, "transitioned_at": iso(timestamp)})
                    ML_ACTIVE.labels(service).set(1)
                    logger.warning("Learned anomaly opened: %s score=%s", key, result["score"])
            else:
                self.candidates.pop(key, None)
                if state and state["status"] == "active":
                    self.recoveries.setdefault(key, timestamp)
                    if (timestamp - self.recoveries[key]).total_seconds() >= cfg.recovery_for_seconds:
                        state.update(status="resolved", resolved_at=iso(timestamp), last_seen=iso(timestamp))
                        self.transitions.append({**state, "transitioned_at": iso(timestamp)})
                        ML_ACTIVE.labels(service).set(0)
                        self.recoveries.pop(key, None)
                        logger.info("Learned anomaly resolved: %s", key)

    @staticmethod
    def _explanation(result: dict[str, Any]) -> str:
        top = ", ".join(f"{t['feature']}={t['value']} (typical {t['typical']})" for t in result["top_features"]) or "no single feature stands out"
        if result.get("group") == "envelope":
            return f"memory is above {ENVELOPE_FACTOR}x the highest value seen in healthy training data; most unusual: {top}."
        group = "resource forest" if result.get("group") == "resource" else "Isolation Forest"
        return f"{group} score {result['score']} is above the threshold {result['threshold']}; most unusual: {top}."

    def active(self) -> list[dict[str, Any]]:
        return [state.copy() for state in self.states.values() if state["status"] == "active"]


def build_detector() -> MlDetector:
    detector = MlDetector()
    try:
        detector.models, detector.metadata = load_bundle(MODEL_DIR)
        ML_MODEL_INFO.labels(detector.metadata["model_version"]).set(1)
    except ModelError as error:
        detector.load_error = str(error)
        logger.error("Learned detector has no usable model: %s", error)
    return detector


detector = build_detector()


async def evaluation_loop() -> None:
    while True:
        try:
            await detector.evaluate()
            detector.healthy = True
            ML_HEALTHY.set(1)
        except Exception:
            detector.healthy = False
            ML_HEALTHY.set(0)
            logger.exception("Learned detection failed")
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


app = FastAPI(title="Learned Anomaly Detector", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> JSONResponse:
    healthy = detector.healthy
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "service": "ml-detector",
            "status": "healthy" if healthy else "unhealthy",
            "model_loaded": bool(detector.models),
            "model_error": detector.load_error,
            "prometheus_url": PROMETHEUS_URL,
            "trained_at": detector.metadata.get("trained_at"),
            **stamp(detector.cfg.model_version, detector.cfg),
        },
    )


@app.get("/anomalies")
async def anomalies() -> dict[str, Any]:
    return {
        "detector_status": "healthy" if detector.healthy else "unhealthy",
        "source": RULE,
        **stamp(detector.cfg.model_version, detector.cfg),
        "active": detector.active(),
        "recent_transitions": list(detector.transitions),
    }


@app.get("/scores")
async def scores() -> dict[str, Any]:
    return {"detector_status": "healthy" if detector.healthy else "unhealthy", "scores": detector.latest}


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()
