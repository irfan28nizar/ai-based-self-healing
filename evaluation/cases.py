"""Turn incident records into scoring cases."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from simulator.clock import EPOCH
from services.incident_recorder.main import parse


def _seconds(value: str | None, origin: datetime) -> int | None:
    return None if not value else round((parse(value) - origin).total_seconds())


def _snapshots(incidents: list[dict[str, Any]], origin: datetime) -> list[dict[str, Any]]:
    out = []
    for incident in incidents:
        for s in incident["diagnosis_snapshots"]:
            out.append(
                {
                    "t": _seconds(s["at"], origin),
                    "service": s["service"],
                    "status": s["status"],
                    "cause_code": s["cause_code"],
                    "confidence": s["confidence"],
                    "codes": [h["cause_code"] for h in s["hypotheses"] if h.get("cause_code")],
                }
            )
    return out


def _anomalies(incidents: list[dict[str, Any]], origin: datetime) -> list[int]:
    return [t for i in incidents for a in i["anomalies"] if (t := _seconds(a["opened_at"], origin)) is not None]


def _proposals(incidents: list[dict[str, Any]], origin: datetime) -> list[dict[str, Any]]:
    out = []
    for incident in incidents:
        for a in incident["actions"]:
            t = _seconds(a["created_at"], origin)
            if t is not None:
                out.append({"t": t, "action_id": a["action_id"], "dry_run": a["dry_run"], "status": a["status"]})
    return out


def synthetic_case(scenario, result: dict[str, Any]) -> dict[str, Any]:
    """One case per twin scenario; times are virtual seconds from the scenario start."""
    incidents = result["incidents"]
    return {
        "source": "synthetic",
        "id": scenario.name,
        "duration": scenario.duration_seconds,
        "phases": [dict(p) for p in scenario.truth],
        "anomalies": _anomalies(incidents, EPOCH),
        "snapshots": _snapshots(incidents, EPOCH),
        "proposals": _proposals(incidents, EPOCH),
        "incident_count": len(incidents),
    }


def reviewed_cases(export: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Cases from `GET /incidents/export?reviewed=true`; times are seconds from each incident's open.

    An incident labelled `unknown` has no usable truth and is returned in the skipped list.
    """
    cases, skipped = [], []
    for item in export.get("cases", []):
        truth = item["truth"]["cause_code"]
        if truth == "unknown":
            skipped.append(item["incident_id"])
            continue
        origin = parse(item["opened_at"])
        pseudo = [item]
        end = _seconds(item["closed_at"], origin)
        times = [s["t"] for s in _snapshots(pseudo, origin)]
        duration = max([end or 0, *times, 1])
        cases.append(
            {
                "source": "reviewed_live",
                "id": item["incident_id"],
                "duration": duration,
                "phases": [{"cause_code": truth, "from": 0, "until": duration, "abstain_ok": truth == "insufficient_evidence"}],
                "anomalies": _anomalies(pseudo, origin),
                "snapshots": _snapshots(pseudo, origin),
                "proposals": _proposals(pseudo, origin),
                "incident_count": 1,
            }
        )
    return cases, skipped
