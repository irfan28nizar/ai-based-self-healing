"""Incident recorder (Phase 7, slice 7.1).

Read-only towards the other components: it polls the detector, analyzer and
controller, groups what they report into incidents and stores them durably in
SQLite. Nothing in the decision path depends on it, and it can neither approve
nor execute anything.

Stored data is allowlisted field by field (see the `_clean_*` helpers): service
names, rule and cause text, confidence bands, IDs, timestamps, numbers and
PromQL text. Request bodies, user/order/transaction IDs and exception text are
never read from the other services, so they cannot be stored.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge
from pydantic import BaseModel

from services.shared.clock import Clock, SystemClock
from services.shared.observability import metrics_response

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

SCHEMA_VERSION = "incident.v1"
OUTCOMES = (
    "self_resolved",
    "resolved_after_action",
    "action_failed",
    "unresolved_at_close",
    "monitoring_lost",
)
SOURCES = ("detector", "analyzer", "controller")
OPEN_PROPOSAL_STATUSES = ("pending", "approved", "executing")
EXECUTED_STATUSES = ("succeeded", "failed", "unknown")
MAX_GAPS = 50
MAX_REVIEWS = 20
NOTE_LIMIT = 500
MAX_SNAPSHOTS = 200
JOIN_TOLERANCE_SECONDS = 60


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass(frozen=True)
class RecorderConfig:
    detector_url: str = "http://localhost:8004"
    analyzer_url: str = "http://localhost:8005"
    controller_url: str = "http://localhost:8006"
    db_path: str = "incidents.db"
    poll_interval_seconds: float = 10.0
    request_timeout_seconds: float = 3.0
    quiet_period_seconds: float = 60.0
    retention_count: int = 500
    retention_days: int = 30
    max_open_seconds: float = 21600.0
    source_loss_close_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> "RecorderConfig":
        return cls(
            detector_url=_env("DETECTOR_URL", cls.detector_url).rstrip("/"),
            analyzer_url=_env("ANALYZER_URL", cls.analyzer_url).rstrip("/"),
            controller_url=_env("CONTROLLER_URL", cls.controller_url).rstrip("/"),
            db_path=_env("RECORDER_DB_PATH", cls.db_path),
            poll_interval_seconds=float(_env("RECORDER_POLL_INTERVAL_SECONDS", "10")),
            request_timeout_seconds=float(_env("RECORDER_REQUEST_TIMEOUT_SECONDS", "3")),
            quiet_period_seconds=float(_env("RECORDER_QUIET_PERIOD_SECONDS", "60")),
            retention_count=int(_env("RECORDER_RETENTION_COUNT", "500")),
            retention_days=int(_env("RECORDER_RETENTION_DAYS", "30")),
            max_open_seconds=float(_env("RECORDER_MAX_OPEN_SECONDS", "21600")),
            source_loss_close_seconds=float(_env("RECORDER_SOURCE_LOSS_CLOSE_SECONDS", "300")),
        )


# ---------------------------------------------------------------------------
# Metrics (bounded labels only)
# ---------------------------------------------------------------------------
REC_HEALTHY = Gauge("rec_recorder_healthy", "1 when all three sources were readable on the last poll.")
REC_OPEN = Gauge("rec_incident_open", "1 while an incident is open.")
REC_SOURCE_UP = Gauge("rec_source_up", "1 when a source was readable on the last poll.", ("source",))
REC_INCIDENTS = Counter("rec_incidents_closed_total", "Incidents closed, by outcome.", ("outcome",))
REC_POLLS = Counter("rec_polls_total", "Recorder polls, by result.", ("result",))
REC_REVIEWS = Counter("rec_reviews_total", "Incident reviews submitted.")
REC_SWEPT = Counter("rec_incidents_swept_total", "Incidents deleted by the retention sweep.")


# ---------------------------------------------------------------------------
# Allowlist helpers: every stored value passes through one of these.
# ---------------------------------------------------------------------------
_PRINTABLE = re.compile(r"[^\x20-\x7e]")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")


def _s(value: Any, limit: int = 200) -> str | None:
    if value is None:
        return None
    return _PRINTABLE.sub("", str(value))[:limit]


def _n(value: Any) -> float | int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, (int, float)) else None


def _ts(value: Any) -> str | None:
    return value if isinstance(value, str) and _TS.match(value) else None


_CODE = re.compile(r"^[a-z_]{1,40}(:[a-z-]{1,30})?$")
_RULES = re.compile(r"^[a-z-]{1,30}\.\d{1,4}$")
_HASH = re.compile(r"^[0-9a-f]{8}$")


def _code(value: Any) -> str | None:
    """A cause_code from the fixed vocabulary shape, else None."""
    return value if isinstance(value, str) and _CODE.match(value) else None


def _stamp(item: dict[str, Any]) -> dict[str, str | None]:
    rules, digest = item.get("rules_version"), item.get("config_hash")
    return {
        "rules_version": rules if isinstance(rules, str) and _RULES.match(rules) else None,
        "config_hash": digest if isinstance(digest, str) and _HASH.match(digest) else None,
    }


def _band(value: Any) -> str | None:
    return value if value in ("high", "medium", "low") else None


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def clean_evidence(item: dict[str, Any]) -> dict[str, Any]:
    observed = item.get("observed")
    if isinstance(observed, list):
        observed = [_s(x, 80) for x in observed[:10]]
    elif isinstance(observed, (int, float)) and not isinstance(observed, bool):
        pass
    else:
        observed = _s(observed, 80)
    return {
        "signal": _s(item.get("signal"), 80),
        "observed": observed,
        "threshold": _s(item.get("threshold"), 80),
        "window": _s(item.get("window"), 20),
        "promql": _s(item.get("promql"), 400),
        "dependency": _s(item.get("dependency"), 40),
        "unit": _s(item.get("unit"), 20),
    }


def clean_anomaly(anomaly: dict[str, Any]) -> dict[str, Any]:
    return {
        "anomaly_id": _s(anomaly.get("id"), 80),
        "rule": _s(anomaly.get("rule"), 40),
        "service": _s(anomaly.get("service"), 40),
        "severity": _s(anomaly.get("severity"), 20),
        "opened_at": _ts(anomaly.get("first_seen")),
        "resolved_at": _ts(anomaly.get("resolved_at")),
        **_stamp(anomaly),
    }


def clean_snapshot(diagnosis: dict[str, Any], at: str) -> dict[str, Any]:
    hypotheses = diagnosis.get("hypotheses") or []
    leading = hypotheses[0] if hypotheses else {}
    return {
        "at": at,
        "service": _s(diagnosis.get("service"), 40),
        "status": _s(diagnosis.get("status"), 40),
        "cause": _s(leading.get("cause"), 120),
        "cause_code": _code(leading.get("cause_code")),
        "confidence": _band(leading.get("confidence")),
        **_stamp(diagnosis),
        "hypotheses": [
            {
                "rank": _n(h.get("rank")),
                "cause": _s(h.get("cause"), 120),
                "cause_code": _code(h.get("cause_code")),
                "confidence": _band(h.get("confidence")),
            }
            for h in hypotheses[:6]
        ],
        "evidence": [clean_evidence(e) for e in (leading.get("evidence") or [])[:8]],
        "related_anomaly_ids": [_s(x, 80) for x in (diagnosis.get("related_anomaly_ids") or [])[:10]],
    }


def clean_strategy(strategy: dict[str, Any] | None) -> dict[str, Any] | None:
    """Bounded copy of the twin's ranking: why the winner won (slice 8.5)."""
    if not isinstance(strategy, dict):
        return None
    return {
        "ranking_version": _s(strategy.get("ranking_version"), 20),
        "calibration": _s((strategy.get("calibration") or {}).get("version"), 40),
        "fault_class": _s(strategy.get("fault_class"), 20),
        "faulty_service": _s(strategy.get("faulty_service"), 40),
        "winner": _s(strategy.get("winner"), 20),
        "candidates": [
            {
                "rank": _n(c.get("rank")),
                "strategy": _s(c.get("strategy"), 20),
                "action_id": _s(c.get("action_id"), 60),
                "score": _n(c.get("score")),
                "restores_health": bool(c.get("restores_health")),
                "predicted_recovery_seconds": _n(c.get("predicted_recovery_seconds")),
                "predicted_failed_requests": _n(c.get("predicted_failed_requests")),
            }
            for c in (strategy.get("candidates") or [])[:8]
        ],
    }


def clean_prediction(prediction: dict[str, Any] | None) -> dict[str, Any] | None:
    """The twin's predicted recovery beside the measured one (slice 8.6)."""
    if not isinstance(prediction, dict):
        return None
    return {
        "strategy": _s(prediction.get("strategy"), 20),
        "predicted_restores_health": bool(prediction.get("predicted_restores_health")),
        "predicted_recovery_seconds": _n(prediction.get("predicted_recovery_seconds")),
        "measured_seconds": _n(prediction.get("measured_seconds")),
        "restored": bool(prediction.get("restored")),
        "error_seconds": _n(prediction.get("error_seconds")),
        "calibration": _s(prediction.get("calibration"), 40),
    }


def clean_action(proposal: dict[str, Any]) -> dict[str, Any]:
    evidence = proposal.get("verification_evidence") or {}
    return {
        "proposal_id": _s(proposal.get("proposal_id"), 40),
        "action_id": _s(proposal.get("action_id"), 60),
        "service": _s(proposal.get("service"), 40),
        "status": _s(proposal.get("status"), 20),
        "dry_run": bool(proposal.get("dry_run")),
        "confidence": _band(proposal.get("confidence")),
        "cause": _s(proposal.get("cause"), 120),
        "cause_code": _code(proposal.get("cause_code")),
        **_stamp(proposal),
        "created_at": _ts(proposal.get("created_at")),
        "approved_at": _ts(proposal.get("approved_at")),
        "approver": _s(proposal.get("approver"), 40),
        "completed_at": _ts(proposal.get("completed_at")),
        "result": _s(proposal.get("result"), 60),
        "strategy": clean_strategy(proposal.get("strategy")),
        "prediction": clean_prediction(proposal.get("prediction")),
        "verification": {
            "query": _s(evidence.get("query"), 400),
            "liveness_query": _s(evidence.get("liveness_query"), 200),
            "target": _n(evidence.get("target")),
            "observed": _n(evidence.get("observed")),
            "observed_liveness": _n(evidence.get("observed_liveness")),
            "window_seconds": _n(evidence.get("window_seconds")),
        }
        if evidence
        else None,
    }


def clean_decision(decision: dict[str, Any]) -> dict[str, Any]:
    return {
        "service": _s(decision.get("service"), 40),
        "outcome": _s(decision.get("outcome"), 20),
        "detail": _s(decision.get("detail"), 80),
        "decided_at": _ts(decision.get("decided_at")),
    }


# ---------------------------------------------------------------------------
# Human review (slice 7.3). Labels live only in the incident store.
# ---------------------------------------------------------------------------
CAUSE_CODE_PATTERN = re.compile(
    r"^(dependency_unavailable:(user|payment)-service"
    r"|dependency_degraded:(user|payment)-service"
    r"|target_unavailable:(user|order|payment)-service"
    r"|local_behavior:order-service"
    r"|multiple_targets_unavailable"
    r"|insufficient_evidence"
    r"|unknown)$"
)
HELPFUL_VALUES = ("yes", "partly", "no")
APPROPRIATE_VALUES = ("yes", "no", "not_applicable")
REVIEWER_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}$")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONG_DIGITS = re.compile(r"\d{6,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ReviewRequest(BaseModel):
    confirmed_cause_code: str
    diagnosis_helpful: str
    action_appropriate: str
    reviewer: str
    note: str | None = None


def validate_review(request: ReviewRequest) -> dict[str, Any]:
    """Return a clean review dict or raise ValueError(reason)."""
    if not CAUSE_CODE_PATTERN.match(request.confirmed_cause_code):
        raise ValueError("invalid_cause_code")
    if request.diagnosis_helpful not in HELPFUL_VALUES:
        raise ValueError("invalid_diagnosis_helpful")
    if request.action_appropriate not in APPROPRIATE_VALUES:
        raise ValueError("invalid_action_appropriate")
    if not REVIEWER_PATTERN.match(request.reviewer.strip()):
        raise ValueError("invalid_reviewer")
    note = request.note.strip() if request.note else None
    if note:
        if len(note) > NOTE_LIMIT:
            raise ValueError("note_too_long")
        if _CONTROL.search(note):
            raise ValueError("note_has_control_characters")
        if _EMAIL.search(note) or _LONG_DIGITS.search(note):
            raise ValueError("note_looks_like_personal_data")
    return {
        "confirmed_cause_code": request.confirmed_cause_code,
        "diagnosis_helpful": request.diagnosis_helpful,
        "action_appropriate": request.action_appropriate,
        "reviewer": request.reviewer.strip(),
        "note": note or None,
    }


def export_reviewed(incidents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Evaluation-format cases from reviewed incidents. The free-text note is left out."""
    cases = []
    for incident in incidents:
        if not incident.get("reviews"):
            continue
        latest = incident["reviews"][-1]
        cases.append(
            {
                "source": "reviewed_live",
                "incident_id": incident["id"],
                "schema_version": incident["schema_version"],
                "opened_at": incident["opened_at"],
                "closed_at": incident["closed_at"],
                "outcome": incident["outcome"],
                "versions": incident["versions"],
                "truth": {
                    "cause_code": latest["confirmed_cause_code"],
                    "diagnosis_helpful": latest["diagnosis_helpful"],
                    "action_appropriate": latest["action_appropriate"],
                    "reviewer": latest["reviewer"],
                    "reviewed_at": latest["reviewed_at"],
                    "review_version": latest["version"],
                },
                "anomalies": incident["anomalies"],
                "diagnosis_snapshots": incident["diagnosis_snapshots"],
                "actions": incident["actions"],
            }
        )
    return cases


def compute_outcome(record: dict[str, Any], reason: str) -> str:
    """Pure outcome rule. `reason` is normal, monitoring_lost or max_open."""
    if reason == "monitoring_lost":
        return "monitoring_lost"
    if reason == "max_open":
        return "unresolved_at_close"
    executed = [a for a in record["actions"] if not a["dry_run"] and a["status"] in EXECUTED_STATUSES]
    if any(a["status"] == "succeeded" for a in executed):
        return "resolved_after_action"
    # An executed action that did not verify (failed or unknown) is not a fix.
    if executed:
        return "action_failed"
    return "self_resolved"


# ---------------------------------------------------------------------------
# Durable store (SQLite from the standard library)
# ---------------------------------------------------------------------------
class IncidentStore:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS incidents ("
            "id TEXT PRIMARY KEY, seq INTEGER NOT NULL, opened_at TEXT NOT NULL, "
            "closed_at TEXT, state TEXT NOT NULL, outcome TEXT, data TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS recorder_audit ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL)"
        )
        self.db.commit()

    def next_seq(self) -> int:
        row = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM incidents").fetchone()
        return int(row[0]) + 1

    def save(self, record: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO incidents (id, seq, opened_at, closed_at, state, outcome, data) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET closed_at=excluded.closed_at, state=excluded.state, "
            "outcome=excluded.outcome, data=excluded.data",
            (
                record["id"],
                record["seq"],
                record["opened_at"],
                record["closed_at"],
                record["state"],
                record["outcome"],
                json.dumps(record, sort_keys=True),
            ),
        )
        self.db.commit()

    def get(self, incident_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT data FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def open_incident(self) -> dict[str, Any] | None:
        row = self.db.execute("SELECT data FROM incidents WHERE state = 'open' ORDER BY seq DESC LIMIT 1").fetchone()
        return json.loads(row[0]) if row else None

    def list(self, state: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = "SELECT data FROM incidents"
        args: list[Any] = []
        if state:
            query += " WHERE state = ?"
            args.append(state)
        query += " ORDER BY seq DESC LIMIT ?"
        args.append(max(1, min(limit, 500)))
        return [json.loads(r[0]) for r in self.db.execute(query, args).fetchall()]

    def count(self) -> int:
        return int(self.db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0])

    def audit(self, at: str, event: str, detail: str) -> None:
        self.db.execute("INSERT INTO recorder_audit (at, event, detail) VALUES (?,?,?)", (at, event, detail))
        self.db.commit()

    def sweep(self, now: datetime, max_count: int, max_days: int) -> int:
        """Delete closed incidents beyond the count or age limits. Open ones stay."""
        cutoff = iso(now - timedelta(days=max_days))
        removed = self.db.execute(
            "DELETE FROM incidents WHERE state = 'closed' AND opened_at < ?", (cutoff,)
        ).rowcount
        extra = self.count() - max_count
        if extra > 0:
            removed += self.db.execute(
                "DELETE FROM incidents WHERE id IN (SELECT id FROM incidents WHERE state = 'closed' "
                "ORDER BY seq ASC LIMIT ?)",
                (extra,),
            ).rowcount
        self.db.commit()
        if removed:
            self.audit(iso(now), "retention_sweep", f"deleted={removed}")
        return removed

    def close(self) -> None:
        self.db.close()


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------
class Recorder:
    def __init__(
        self,
        config: RecorderConfig | None = None,
        clock: Clock | None = None,
        store: IncidentStore | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self.store = store or IncidentStore(self.cfg.db_path)
        self.client = httpx.AsyncClient(timeout=self.cfg.request_timeout_seconds)
        self.healthy = False
        self.source_errors: list[str] = list(SOURCES)
        self.last_poll_at: str | None = None
        self._last_poll_dt: datetime | None = None
        self.current: dict[str, Any] | None = self.store.open_incident()
        self._loss_since: datetime | None = None
        REC_OPEN.set(1 if self.current else 0)

    @property
    def cfg(self) -> RecorderConfig:
        return self._config or RecorderConfig.from_env()

    def _now(self) -> datetime:
        return (self._clock or SystemClock()).now()

    # -- I/O (rebound by the simulator in slice 7.4) --------------------------
    async def _get(self, url: str) -> dict[str, Any]:
        response = await self.client.get(url)
        response.raise_for_status()
        return response.json()

    async def read_anomalies(self) -> dict[str, Any]:
        return await self._get(f"{self.cfg.detector_url}/anomalies")

    async def read_diagnoses(self) -> dict[str, Any]:
        return await self._get(f"{self.cfg.analyzer_url}/diagnoses")

    async def read_proposals(self) -> dict[str, Any]:
        return await self._get(f"{self.cfg.controller_url}/proposals")

    async def read_decisions(self) -> dict[str, Any]:
        return await self._get(f"{self.cfg.controller_url}/decisions")

    async def close(self) -> None:
        await self.client.aclose()
        self.store.close()

    # -- polling -------------------------------------------------------------
    async def poll(self) -> None:
        now = self._now()
        self.last_poll_at = iso(now)
        data: dict[str, Any] = {}
        errors: list[str] = []
        for name, reader in (
            ("detector", self.read_anomalies),
            ("analyzer", self.read_diagnoses),
            ("controller", self.read_proposals),
        ):
            try:
                data[name] = await reader()
            except (httpx.HTTPError, ValueError):
                errors.append(name)
        status_keys = {"detector": "detector_status", "analyzer": "analyzer_status", "controller": "controller_status"}
        for name, payload in data.items():
            # A component that reports itself unhealthy is serving stale data.
            if payload.get(status_keys[name]) != "healthy" and name not in errors:
                errors.append(name)
        decisions: list[dict[str, Any]] = []
        if not errors:
            try:
                decisions = (await self.read_decisions()).get("decisions", [])
            except (httpx.HTTPError, ValueError):
                errors.append("controller")

        self.source_errors = errors
        self.healthy = not errors
        for name in SOURCES:
            REC_SOURCE_UP.labels(name).set(0 if name in errors else 1)
        REC_HEALTHY.set(1 if self.healthy else 0)
        REC_POLLS.labels("error" if errors else "ok").inc()

        if errors:
            self._handle_loss(now, errors)
        else:
            self._loss_since = None
            self._handle_data(now, data, decisions)
        self._last_poll_dt = now

    def _handle_loss(self, now: datetime, errors: list[str]) -> None:
        """Never open or close on missing data; note the gap and give up eventually."""
        if self._loss_since is None:
            self._loss_since = now
        incident = self.current
        if incident is None:
            return
        gaps = incident["gaps"]
        continuing = bool(gaps) and self._last_poll_dt is not None and gaps[-1]["to"] == iso(self._last_poll_dt)
        if continuing:
            gaps[-1]["to"] = iso(now)
            gaps[-1]["sources"] = sorted(set(gaps[-1]["sources"]) | set(errors))
        elif len(gaps) < MAX_GAPS:
            gaps.append({"sources": sorted(errors), "from": iso(now), "to": iso(now)})
        if (now - self._loss_since).total_seconds() >= self.cfg.source_loss_close_seconds:
            self._close(now, "monitoring_lost")
        else:
            self.store.save(incident)

    def _handle_data(self, now: datetime, data: dict[str, Any], decisions: list[dict[str, Any]]) -> None:
        active = [a for a in data["detector"].get("active", []) if a.get("status") == "active"]
        proposals = data["controller"].get("proposals", [])
        busy = any(p.get("status") in OPEN_PROPOSAL_STATUSES for p in proposals)

        if self.current is None:
            if not active:
                return
            seq = self.store.next_seq()
            self.current = {
                "schema_version": SCHEMA_VERSION,
                "id": f"inc-{seq}",
                "seq": seq,
                "state": "open",
                "opened_at": iso(now),
                "closed_at": None,
                "last_active_at": iso(now),
                "outcome": None,
                "anomalies": [],
                "diagnosis_snapshots": [],
                "actions": [],
                "decisions": [],
                "gaps": [],
                "versions": {},
                "reviews": [],
            }
            REC_OPEN.set(1)
            logger.warning("Incident opened: %s", self.current["id"])

        incident = self.current
        opened = parse(incident["opened_at"])
        floor = opened - timedelta(seconds=JOIN_TOLERANCE_SECONDS)

        self._merge_anomalies(incident, active, data["detector"].get("recent_transitions", []), floor)
        active_diagnoses = data["analyzer"].get("active_diagnoses", [])
        for diagnosis in active_diagnoses:
            self._merge_snapshot(incident, diagnosis, iso(now))
        self._note_cleared(incident, {_s(d.get("service"), 40) for d in active_diagnoses}, iso(now))
        for proposal in proposals:
            created = proposal.get("created_at")
            if _ts(created) and parse(created) >= floor:
                self._merge_action(incident, clean_action(proposal))
        for decision in decisions:
            clean = clean_decision(decision)
            if clean["decided_at"] and parse(clean["decided_at"]) >= floor and clean not in incident["decisions"]:
                incident["decisions"].append(clean)

        self._note_versions(incident, "detector", data["detector"])
        self._note_versions(incident, "analyzer", data["analyzer"])
        self._note_versions(incident, "controller", data["controller"])
        if active or busy:
            incident["last_active_at"] = iso(now)

        quiet = (now - parse(incident["last_active_at"])).total_seconds()
        if (now - opened).total_seconds() >= self.cfg.max_open_seconds:
            self._close(now, "max_open")
        elif quiet >= self.cfg.quiet_period_seconds:
            self._close(now, "normal")
        else:
            self.store.save(incident)

    @staticmethod
    def _note_versions(incident: dict[str, Any], component: str, payload: dict[str, Any]) -> None:
        """Record each distinct rules_version@config_hash a component reported."""
        stamp = _stamp(payload)
        if not stamp["rules_version"] or not stamp["config_hash"]:
            return
        entry = f"{stamp['rules_version']}@{stamp['config_hash']}"
        seen = incident["versions"].setdefault(component, [])
        if entry not in seen and len(seen) < 10:
            seen.append(entry)

    @staticmethod
    def _merge_anomalies(incident: dict[str, Any], active: list[dict[str, Any]], transitions: list[dict[str, Any]], floor: datetime) -> None:
        seen = {(a["anomaly_id"], a["opened_at"]): a for a in incident["anomalies"]}
        for raw in list(active) + [t for t in transitions if t.get("status") == "resolved"]:
            clean = clean_anomaly(raw)
            if not clean["opened_at"] or not clean["anomaly_id"]:
                continue
            key = (clean["anomaly_id"], clean["opened_at"])
            if key in seen:
                if clean["resolved_at"]:
                    seen[key]["resolved_at"] = clean["resolved_at"]
            elif raw.get("status") == "active" or parse(clean["opened_at"]) >= floor:
                incident["anomalies"].append(clean)
                seen[key] = clean

    @staticmethod
    def _merge_snapshot(incident: dict[str, Any], diagnosis: dict[str, Any], at: str) -> None:
        snapshot = clean_snapshot(diagnosis, at)
        last = next((s for s in reversed(incident["diagnosis_snapshots"]) if s["service"] == snapshot["service"]), None)
        key = ("status", "cause", "cause_code", "confidence", "rules_version", "config_hash")
        if last is None or any(last[k] != snapshot[k] for k in key):
            if len(incident["diagnosis_snapshots"]) < MAX_SNAPSHOTS:
                incident["diagnosis_snapshots"].append(snapshot)

    @staticmethod
    def _note_cleared(incident: dict[str, Any], current: set[str | None], at: str) -> None:
        """Record when a service's diagnosis disappears, so a stale one is not read as standing."""
        latest: dict[str | None, dict[str, Any]] = {}
        for snapshot in incident["diagnosis_snapshots"]:
            latest[snapshot["service"]] = snapshot
        for service, snapshot in latest.items():
            if service not in current and snapshot["status"] != "cleared":
                if len(incident["diagnosis_snapshots"]) < MAX_SNAPSHOTS:
                    incident["diagnosis_snapshots"].append(
                        {
                            "at": at, "service": service, "status": "cleared", "cause": None,
                            "cause_code": None, "confidence": None, "rules_version": None,
                            "config_hash": None, "hypotheses": [], "evidence": [], "related_anomaly_ids": [],
                        }
                    )

    @staticmethod
    def _merge_action(incident: dict[str, Any], action: dict[str, Any]) -> None:
        for index, existing in enumerate(incident["actions"]):
            if existing["proposal_id"] == action["proposal_id"]:
                incident["actions"][index] = action
                return
        incident["actions"].append(action)

    def _close(self, now: datetime, reason: str) -> None:
        incident = self.current
        assert incident is not None
        incident["state"] = "closed"
        incident["closed_at"] = incident["last_active_at"] if reason == "normal" else iso(now)
        incident["outcome"] = compute_outcome(incident, reason)
        self.store.save(incident)
        REC_INCIDENTS.labels(incident["outcome"]).inc()
        REC_OPEN.set(0)
        logger.info("Incident closed: %s (%s)", incident["id"], incident["outcome"])
        self.current = None
        swept = self.store.sweep(now, self.cfg.retention_count, self.cfg.retention_days)
        if swept:
            REC_SWEPT.inc(swept)

    def add_review(self, incident_id: str, request: ReviewRequest) -> dict[str, Any]:
        """Append a review (replacing earlier ones as the latest, keeping history)."""
        incident = self.store.get(incident_id)
        if incident is None:
            raise KeyError(incident_id)
        if incident["state"] != "closed":
            raise ValueError("incident_open")
        clean = validate_review(request)
        reviews = incident.setdefault("reviews", [])
        if len(reviews) >= MAX_REVIEWS:
            raise ValueError("review_limit_reached")
        review = {"version": len(reviews) + 1, "reviewed_at": iso(self._now()), **clean}
        reviews.append(review)
        self.store.save(incident)
        self.store.audit(review["reviewed_at"], "review", f"incident={incident_id} version={review['version']}")
        REC_REVIEWS.inc()
        return incident

    def snapshot(self) -> dict[str, Any]:
        return {
            "recorder_status": "healthy" if self.healthy else "degraded",
            "source_errors": self.source_errors,
            "last_poll_at": self.last_poll_at,
            "open_incident": self.current["id"] if self.current else None,
            "stored_incidents": self.store.count(),
        }


recorder: Recorder | None = None


def get_recorder() -> Recorder:
    global recorder
    if recorder is None:
        recorder = Recorder()
    return recorder


async def poll_loop(instance: Recorder) -> None:
    while True:
        try:
            await instance.poll()
        except Exception:
            instance.healthy = False
            REC_HEALTHY.set(0)
            logger.exception("Incident recorder poll failed")
        await asyncio.sleep(instance.cfg.poll_interval_seconds)


@asynccontextmanager
async def lifespan(_: FastAPI):
    instance = get_recorder()
    task = asyncio.create_task(poll_loop(instance))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await instance.close()


app = FastAPI(title="Incident Recorder", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> JSONResponse:
    instance = get_recorder()
    return JSONResponse(
        status_code=200 if instance.healthy else 503,
        content={"service": "incident-recorder", **instance.snapshot()},
    )


@app.get("/incidents")
async def list_incidents(state: str | None = None, limit: int = 50) -> dict[str, Any]:
    if state not in (None, "open", "closed"):
        raise HTTPException(status_code=422, detail="state must be open or closed")
    return {"incidents": get_recorder().store.list(state, limit)}


@app.get("/incidents/export")
async def export_incidents(reviewed: bool = True) -> dict[str, Any]:
    """Reviewed incidents in the evaluation format (slice 7.4 consumes this)."""
    if not reviewed:
        raise HTTPException(status_code=422, detail="only reviewed=true is supported")
    store = get_recorder().store
    return {"cases": export_reviewed(store.list("closed", 500))}


@app.post("/incidents/{incident_id}/review")
async def review_incident(incident_id: str, request: ReviewRequest) -> dict[str, Any]:
    """Confirm or correct an incident's cause. Reviewer names are claims until Phase 8."""
    try:
        incident = get_recorder().add_review(incident_id, request)
    except KeyError:
        raise HTTPException(status_code=404, detail="Incident not found")
    except ValueError as error:
        raise HTTPException(status_code=409 if str(error) in ("incident_open", "review_limit_reached") else 422, detail=str(error))
    return incident


@app.get("/incidents/{incident_id}")
async def get_incident(incident_id: str) -> dict[str, Any]:
    incident = get_recorder().store.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="Incident not found")
    return incident


@app.get("/metrics", include_in_schema=False)
async def metrics():
    return metrics_response()
