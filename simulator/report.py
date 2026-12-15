"""Metrics, JSON and Markdown reports, and baseline comparison. All SIMULATED."""
from __future__ import annotations

import difflib
import json
from typing import Any

from simulator import BANNER
from simulator.expect import CLEARING_MODES

_DETAIL_ORDER = ("id", "service", "component", "kind", "mode", "cause", "confidence", "status", "result", "action_id", "proposal_id", "allowed", "reason", "target", "ok", "healthy", "active", "severity", "change", "value")


def _first(events, kind):
    return next((e for e in events if e["type"] == kind), None)


def compute_metrics(result: dict[str, Any], scenario) -> dict[str, Any]:
    events = result["events"]
    faults = [f for f in scenario.faults if f.mode not in CLEARING_MODES]
    clears = [f for f in scenario.faults if f.mode in CLEARING_MODES]
    fault_t = min((f.at for f in faults), default=None)
    clear_t = max((f.at for f in clears), default=None)
    opened = [e for e in events if e["type"] == "anomaly_opened"]
    resolved = [e for e in events if e["type"] == "anomaly_resolved"]
    diagnoses = [e for e in events if e["type"] == "diagnosis"]
    actionable = [e for e in diagnoses if e["status"] == "diagnosed"]
    created = [e for e in events if e["type"] == "proposal_created"]
    actions = [e for e in events if e["type"] == "action_call"]
    policies = [e for e in events if e["type"] == "policy"]

    def delay(event):
        return None if event is None or fault_t is None else event["t"] - fault_t

    if fault_t is None:
        assessment = "healthy" if not opened else "false_alarm"
    elif not opened:
        assessment = "undetectable"
    else:
        assessment = "detected"
    must_not_act = bool(scenario.expect.get("must_not_act"))
    return {
        "assessment": assessment,
        "detection_delay_seconds": delay(opened[0] if opened else None),
        "diagnosis_delay_seconds": delay(actionable[0] if actionable else None),
        "time_to_proposal_seconds": delay(created[0] if created else None),
        "time_to_recovery_seconds": (resolved[-1]["t"] - clear_t) if resolved and clear_t is not None and len(resolved) >= len({e["id"] for e in opened}) else None,
        "missed_detections": 1 if assessment == "undetectable" else 0,
        "false_actions": len(actions) if must_not_act else 0,
        "abstentions": sum(1 for p in policies if not p["allowed"]),
        "proposals_created": len(created),
        "anomalies_opened": len(opened),
        "diagnosis_events": len(diagnoses),
        "insufficient_evidence_share": round(sum(1 for d in diagnoses if d["status"] == "insufficient_evidence") / len(diagnoses), 3) if diagnoses else None,
    }


def timeline_lines(events: list[dict[str, Any]]) -> list[str]:
    lines = []
    for event in events:
        details = " ".join(f"{k}={event[k]}" for k in _DETAIL_ORDER if k in event and event[k] is not None)
        lines.append(f"t={event['t']:>4} {event['type']} {details}".rstrip())
    return lines


def build_report(result: dict[str, Any], scenario) -> dict[str, Any]:
    """Full report: everything in the run plus metrics. Always labelled simulated."""
    return {
        "simulated": True,
        "banner": BANNER,
        "scenario": scenario.name,
        "description": scenario.description,
        "outcome": result["outcome"],
        "known_failure": result.get("known_failure"),
        "finding": result.get("finding", ""),
        "metrics": compute_metrics(result, scenario),
        "checks": result["checks"],
        "config": result["config"],
        "timeline": timeline_lines(result["events"]),
        "events": result["events"],
        "final": result["final"],
    }


def build_summary(report: dict[str, Any]) -> dict[str, Any]:
    """Compact, stable form stored as the baseline and used by ``compare``."""
    return {
        "simulated": True,
        "scenario": report["scenario"],
        "outcome": report["outcome"],
        "known_failure": report["known_failure"],
        "metrics": report["metrics"],
        "failed_checks": [c["check"] for c in report["checks"] if not c["passed"]],
        "timeline": [line for line in report["timeline"] if " health " not in line or "healthy=False" in line],
    }


def dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def to_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    out = [f"> **{BANNER}**", "", f"# Scenario: {report['scenario']}", "", report["description"], ""]
    out.append(f"**Outcome:** `{report['outcome']}`" + (f" (known failure {report['known_failure']})" if report["known_failure"] else ""))
    if report["finding"]:
        out += ["", f"**Finding:** {report['finding']}"]
    out += ["", "## Metrics", "", "| Metric | Value |", "| --- | --- |"]
    out += [f"| {k} | {v} |" for k, v in m.items()]
    out += ["", "## Checks", "", "| Check | Result | Detail |", "| --- | --- | --- |"]
    out += [f"| {c['check']} | {'pass' if c['passed'] else 'FAIL'} | {c['detail']} |" for c in report["checks"]]
    out += ["", "## Timeline", "", "```text", *report["timeline"], "```", ""]
    return "\n".join(out)


def compare(baseline: dict[str, Any] | None, current: dict[str, Any]) -> list[str]:
    """Readable differences between a stored summary and a fresh one."""
    name = current["scenario"]
    if baseline is None:
        return [f"{name}: no baseline recorded"]
    diffs: list[str] = []
    for key in ("outcome", "known_failure", "failed_checks"):
        if baseline.get(key) != current.get(key):
            diffs.append(f"{name}: {key}: {baseline.get(key)!r} -> {current.get(key)!r}")
    for key in sorted(set(baseline["metrics"]) | set(current["metrics"])):
        before, after = baseline["metrics"].get(key), current["metrics"].get(key)
        if before != after:
            diffs.append(f"{name}: metric {key}: {before} -> {after}")
    if baseline["timeline"] != current["timeline"]:
        for line in difflib.unified_diff(baseline["timeline"], current["timeline"], "baseline", "current", n=0, lineterm=""):
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
                diffs.append(f"{name}: timeline {line}")
    return diffs
