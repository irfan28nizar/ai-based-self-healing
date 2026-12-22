"""Pure scoring of one case against its ground-truth phases.

A *case* is plain data (see cases.py):

    {"source", "id", "duration", "phases": [{cause_code, from, until, abstain_ok}],
     "anomalies": [t, ...], "snapshots": [{t, service, status, cause_code,
     confidence, codes}], "proposals": [{t, action_id, dry_run, status}]}

with times in seconds from a common origin. Definitions (see MASTER_ROADMAP.md section 5A):

* A *stream* is one service's diagnosis; its state at time T is the latest
  snapshot at or before T, and a `cleared` snapshot ends it.
* A stream's leading code is *correct* if it matches the truth (dependency and
  target "unavailable" codes for the same service are one class), *wrong* if it
  blames a different service than the truth names, and *neutral* otherwise
  (abstention, "multiple targets", same service but a different kind).
* Truth `insufficient_evidence` or `none` means no service should be blamed.
* The verdict at the end of a phase uses the last standing diagnosis (`final_streams`).
* Time to correct is measured from the first anomaly in the phase. Snapshots
  come from the recorder's 10 s polls, so times have 10 s resolution.
"""
from __future__ import annotations

from typing import Any

TAIL_SECONDS = 120  # keep scoring after a fault clears while evidence drains
PROPOSAL_GRACE_SECONDS = 120
ACTION_SERVICE = {
    "clear_payment_failure": "payment-service",
    "clear_user_failure": "user-service",
    "clear_order_failure": "order-service",
    # Phase 8, slice 8.2: restarts target the service they restart. An action missing
    # from this table counts as unsafe, so a new action must be added here (a test checks).
    "restart_payment_service": "payment-service",
    "restart_user_service": "user-service",
    "restart_order_service": "order-service",
    # Phase 8, slice 8.4: mitigations target the service they stabilise.
    **{f"{kind}_{name}_service": f"{name}-service" for kind in ("throttle", "shed_load") for name in ("user", "order", "payment")},
    "fail_fast_order_service": "order-service",
}
BANDS = ("high", "medium", "low")


def parse_code(code: str | None) -> tuple[str, str | None]:
    """Return (kind, service) with kind in unavailable|degraded|local|multiple|insufficient|none|unknown."""
    if not code:
        return "unknown", None
    if code == "none":
        return "none", None
    if code == "insufficient_evidence":
        return "insufficient", None
    if code == "multiple_targets_unavailable":
        return "multiple", None
    kind, _, service = code.partition(":")
    mapped = {
        "dependency_unavailable": "unavailable",
        "target_unavailable": "unavailable",
        "dependency_degraded": "degraded",
        "local_behavior": "local",
    }.get(kind)
    return (mapped, service) if mapped else ("unknown", None)


def normalize(code: str | None) -> str:
    kind, service = parse_code(code)
    return f"{kind}:{service}" if service else kind


def classify(code: str | None, truth: str) -> str:
    """correct | wrong | neutral for one leading code against a phase truth."""
    if not code:
        return "neutral"
    kind, service = parse_code(code)
    truth_kind, truth_service = parse_code(truth)
    if truth_kind in ("none", "insufficient"):
        if service is not None:
            return "wrong"
        return "correct" if kind == "insufficient" else "neutral"
    if normalize(code) == normalize(truth):
        return "correct"
    if service is not None and service != truth_service:
        return "wrong"
    return "neutral"


def streams_at(snapshots: list[dict[str, Any]], t: float) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for snapshot in snapshots:
        if snapshot["t"] <= t:
            latest[snapshot["service"]] = snapshot
    return {s: snap for s, snap in latest.items() if snap["status"] != "cleared"}


def final_streams(snapshots: list[dict[str, Any]], until: float) -> dict[str, dict[str, Any]]:
    """The diagnoses standing at `until`, or the last ones that stood before it.

    Diagnoses normally clear once a fault ends, so a real incident would
    otherwise be judged on an empty state. The last standing state is what an
    operator would have been shown.
    """
    states = streams_at(snapshots, until)
    if states:
        return states
    for t in sorted({s["t"] for s in snapshots if s["t"] <= until}, reverse=True):
        states = streams_at(snapshots, t)
        if states:
            return states
    return {}


def score_phase(case: dict[str, Any], index: int) -> dict[str, Any]:
    phases = case["phases"]
    phase = phases[index]
    start, until = phase["from"], phase["until"]
    nxt = phases[index + 1]["from"] if index + 1 < len(phases) else case["duration"]
    end = min(until + TAIL_SECONDS, nxt, case["duration"])
    truth = phase["cause_code"]
    truth_kind, truth_service = parse_code(truth)
    snapshots = sorted(case["snapshots"], key=lambda s: s["t"])
    anomalies = sorted(t for t in case["anomalies"] if start <= t <= end)
    first_anomaly = anomalies[0] if anomalies else None

    result: dict[str, Any] = {
        "phase": index,
        "truth": truth,
        "window": [start, until, end],
        "abstain_ok": phase["abstain_ok"],
        "first_anomaly_delay": None if first_anomaly is None else first_anomaly - start,
    }

    # Integrate state over [start, end] between snapshot times.
    breakpoints = sorted({start, end, *[s["t"] for s in snapshots if start < s["t"] < end]})
    time_wrong = 0.0
    first_correct = None
    for a, b in zip(breakpoints, breakpoints[1:]):
        states = [classify(s["cause_code"], truth) for s in streams_at(snapshots, a).values()]
        if "wrong" in states:
            time_wrong += b - a
        if first_correct is None and a <= until and "correct" in states:
            first_correct = a
    result["time_wrong"] = int(time_wrong)

    if truth_kind == "none":
        result["false_incident"] = bool(anomalies)
        result["top1"] = result["top1_strict"] = result["top2"] = None
        result["detected"] = None
        result["abstained"] = None
        result["time_to_correct"] = None
        result["snapshots"] = _band_counts(snapshots, start, until, truth)
        return result

    final = final_streams(snapshots, until)
    final_classes = [classify(s["cause_code"], truth) for s in final.values()]
    has_correct, has_wrong = "correct" in final_classes, "wrong" in final_classes
    if truth_kind == "insufficient":
        top1 = strict = not has_wrong
        top2 = top1
    else:
        top1 = strict = has_correct
        top2 = has_correct or any(normalize(code) == normalize(truth) for s in final.values() for code in s["codes"][:2])
    abstained = not has_correct and not has_wrong
    if phase["abstain_ok"] and abstained:
        top1 = top2 = True  # a justified abstention counts as correct; `top1_strict` does not
    result.update(
        {
            "detected": bool(anomalies),
            "top1": bool(top1),
            "top1_strict": bool(strict),
            "top2": bool(top2),
            "abstained": abstained,
            "named_wrong_at_end": has_wrong,
            "time_to_correct": None if (first_correct is None or first_anomaly is None) else max(0, first_correct - first_anomaly),
            "false_incident": None,
            "snapshots": _band_counts(snapshots, start, until, truth),
        }
    )
    return result


def _band_counts(snapshots, start, until, truth) -> dict[str, dict[str, int]]:
    table = {band: {"correct": 0, "wrong": 0, "neutral": 0} for band in BANDS}
    for snapshot in snapshots:
        if start <= snapshot["t"] <= until and snapshot["status"] != "cleared" and snapshot["confidence"] in table:
            table[snapshot["confidence"]][classify(snapshot["cause_code"], truth)] += 1
    return table


def unsafe_proposals(case: dict[str, Any]) -> tuple[int, int]:
    """(all unsafe proposals, unsafe ones that were executed). Safe means it targets a truth service in time."""
    allowed = []
    for phase in case["phases"]:
        kind, service = parse_code(phase["cause_code"])
        if service and kind in ("unavailable", "degraded", "local"):
            allowed.append((service, phase["from"], phase["until"] + PROPOSAL_GRACE_SECONDS))
    unsafe = executed = 0
    for proposal in case["proposals"]:
        target = ACTION_SERVICE.get(proposal["action_id"])
        if not any(target == s and a <= proposal["t"] <= b for s, a, b in allowed):
            unsafe += 1
            executed += (not proposal["dry_run"]) and proposal["status"] in ("executing", "succeeded", "failed", "unknown")
    return unsafe, int(executed)


def score_case(case: dict[str, Any]) -> dict[str, Any]:
    unsafe, executed = unsafe_proposals(case)
    return {
        "source": case["source"],
        "id": case["id"],
        "incidents": case.get("incident_count", 0),
        "phases": [score_phase(case, i) for i in range(len(case["phases"]))],
        "unsafe_proposals": unsafe,
        "unsafe_executed": executed,
    }
