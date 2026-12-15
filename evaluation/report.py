"""Aggregate scored cases, render reports, compare against a baseline."""
from __future__ import annotations

import json
from typing import Any

from evaluation import BANNER, EVALUATION_VERSION
from evaluation.scoring import BANDS, parse_code


def _rate(num: int, den: int) -> float | None:
    return None if den == 0 else round(num / den, 4)


def summarize(scored: list[dict[str, Any]]) -> dict[str, Any]:
    phases = [dict(p, case=c["id"]) for c in scored for p in c["phases"]]
    fault = [p for p in phases if p["top1"] is not None]
    none = [p for p in phases if p["top1"] is None]
    ttc = [p["time_to_correct"] for p in fault if p["time_to_correct"] is not None]
    wrong = [p["time_wrong"] for p in phases]
    bands = {b: {"snapshots": 0, "correct": 0, "wrong": 0, "neutral": 0} for b in BANDS}
    for p in phases:
        for band, counts in p["snapshots"].items():
            for k, v in counts.items():
                bands[band][k] += v
                bands[band]["snapshots"] += v
    for counts in bands.values():
        counts["correct_share_of_decided"] = _rate(counts["correct"], counts["correct"] + counts["wrong"])
    abstain_ok = [p for p in fault if p["abstain_ok"]]
    abstained = [p for p in fault if p["abstained"]]
    by_service: dict[str, dict[str, Any]] = {}
    for p in phases:
        _, service = parse_code(p["truth"])
        key = service or p["truth"]
        row = by_service.setdefault(key, {"phases": 0, "top1_correct": 0, "top1_scored": 0, "time_wrong_total": 0})
        row["phases"] += 1
        row["top1_scored"] += p["top1"] is not None
        row["top1_correct"] += bool(p["top1"])
        row["time_wrong_total"] += p["time_wrong"]
    return {
        "cases": len(scored),
        "phases": len(phases),
        "top1": {"correct": sum(bool(p["top1"]) for p in fault), "scored": len(fault), "rate": _rate(sum(bool(p["top1"]) for p in fault), len(fault))},
        "top1_strict": {"correct": sum(bool(p["top1_strict"]) for p in fault), "scored": len(fault), "rate": _rate(sum(bool(p["top1_strict"]) for p in fault), len(fault))},
        "top2": {"correct": sum(bool(p["top2"]) for p in fault), "scored": len(fault), "rate": _rate(sum(bool(p["top2"]) for p in fault), len(fault))},
        "detection": {"fault_phases": len(fault), "missed": sum(not p["detected"] for p in fault)},
        "time_to_correct": {"n": len(ttc), "mean": round(sum(ttc) / len(ttc), 2) if ttc else None, "max": max(ttc) if ttc else None},
        "time_wrong": {"total_seconds": sum(wrong), "phases_with_wrong": sum(1 for w in wrong if w), "max": max(wrong) if wrong else 0},
        "false_incidents": {"no_fault_phases": len(none), "false": sum(bool(p["false_incident"]) for p in none)},
        "confidence": bands,
        "abstention": {
            "abstained": len(abstained),
            "justified": sum(bool(p["abstain_ok"]) for p in abstained),
            "abstain_ok_phases": len(abstain_ok),
            "abstain_ok_abstained": sum(bool(p["abstained"]) for p in abstain_ok),
            "named_wrong_when_abstain_ok": sum(bool(p["named_wrong_at_end"]) for p in abstain_ok),
        },
        "unsafe": {"proposals": sum(c["unsafe_proposals"] for c in scored), "executed": sum(c["unsafe_executed"] for c in scored)},
        "by_service": dict(sorted(by_service.items())),
    }


def build_report(source: str, scored: list[dict[str, Any]], rules: dict[str, str], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    report = {
        "evaluation_version": EVALUATION_VERSION,
        "set": source,
        "simulated": source == "synthetic",
        "banner": BANNER if source == "synthetic" else "Reviewed live incidents (human labels); small sets are indicative only",
        "rules": rules,
        "summary": summarize(scored),
        "cases": scored,
    }
    if extra:
        report.update(extra)
    return report


def dumps(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def to_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [f"# Evaluation: {report['set']} set", "", report["banner"], "", f"Rules: {report['rules']}", ""]
    if report["set"] != "synthetic":
        lines += [f"**{s['cases']} case(s). Do not promote a rule change on this set alone.**", ""]
    lines += [
        "| Metric | Value |", "| --- | --- |",
        f"| Cases / phases | {s['cases']} / {s['phases']} |",
        f"| Top-1 accuracy (abstention counts when justified) | {s['top1']['correct']}/{s['top1']['scored']} = {s['top1']['rate']} |",
        f"| Top-1 strict | {s['top1_strict']['correct']}/{s['top1_strict']['scored']} = {s['top1_strict']['rate']} |",
        f"| Top-2 accuracy | {s['top2']['correct']}/{s['top2']['scored']} = {s['top2']['rate']} |",
        f"| Missed detections | {s['detection']['missed']} of {s['detection']['fault_phases']} |",
        f"| Time to correct (mean / max, s) | {s['time_to_correct']['mean']} / {s['time_to_correct']['max']} |",
        f"| Time wrong (total s / phases / max s) | {s['time_wrong']['total_seconds']} / {s['time_wrong']['phases_with_wrong']} / {s['time_wrong']['max']} |",
        f"| False incidents | {s['false_incidents']['false']} of {s['false_incidents']['no_fault_phases']} no-fault phases |",
        f"| Unsafe proposals / executed | {s['unsafe']['proposals']} / {s['unsafe']['executed']} |",
        f"| Abstentions justified | {s['abstention']['justified']} of {s['abstention']['abstained']} |",
        "", "## Confidence bands (counts, not probabilities)", "",
        "| Band | Snapshots | Correct | Wrong | Neutral | Correct share of decided |", "| --- | --- | --- | --- | --- | --- |",
    ]
    for band, c in s["confidence"].items():
        lines.append(f"| {band} | {c['snapshots']} | {c['correct']} | {c['wrong']} | {c['neutral']} | {c['correct_share_of_decided']} |")
    lines += ["", "## By true cause service", "", "| Service | Phases | Top-1 | Time wrong (s) |", "| --- | --- | --- | --- |"]
    for service, r in s["by_service"].items():
        lines.append(f"| {service} | {r['phases']} | {r['top1_correct']}/{r['top1_scored']} | {r['time_wrong_total']} |")
    lines += ["", "## Cases", "", "| Case | Phase | Truth | Top-1 | Time wrong | Time to correct |", "| --- | --- | --- | --- | --- | --- |"]
    for c in report["cases"]:
        for p in c["phases"]:
            lines.append(f"| {c['id']} | {p['phase']} | {p['truth']} | {p['top1']} | {p['time_wrong']} | {p['time_to_correct']} |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- comparison
def _flatten(prefix: str, value: Any, out: dict[str, Any]) -> None:
    if isinstance(value, dict):
        for k in sorted(value):
            _flatten(f"{prefix}.{k}" if prefix else str(k), value[k], out)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _flatten(f"{prefix}[{i}]", item, out)
    else:
        out[prefix] = value


# Summary keys where a move in the given direction is a regression.
WORSE_WHEN_LOWER = ("summary.top1.rate", "summary.top1_strict.rate", "summary.top2.rate", "summary.abstention.justified")
WORSE_WHEN_HIGHER = (
    "summary.time_wrong.total_seconds", "summary.time_wrong.max", "summary.unsafe.proposals", "summary.unsafe.executed",
    "summary.detection.missed", "summary.false_incidents.false", "summary.abstention.named_wrong_when_abstain_ok",
    "summary.time_to_correct.mean",
)


_PER_CASE_HIGHER = ("time_wrong", "unsafe_proposals", "unsafe_executed")
_PER_CASE_TRUE_TO_FALSE = ("top1", "top1_strict", "top2", "detected")


def _by_case(report: dict[str, Any]) -> dict[str, Any]:
    out = dict(report)
    out["cases"] = {c["id"]: c for c in report.get("cases", [])}
    return out


def _case_regression(key: str, old: Any, new: Any) -> bool:
    leaf = key.rsplit(".", 1)[-1]
    if leaf in _PER_CASE_HIGHER and isinstance(old, (int, float)) and isinstance(new, (int, float)):
        return new > old
    if leaf in _PER_CASE_TRUE_TO_FALSE:
        return old is True and new is False
    if leaf == "false_incident":
        return old is False and new is True
    return False


def compare(baseline: dict[str, Any] | None, current: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (all differences, the subset that are regressions). Exact match is required.

    Cases are matched by name. Aggregate metrics are only judged as better or worse
    when the case set is identical; if cases were added or removed they are not
    comparable, so only per-case changes can be regressions.
    """
    if baseline is None:
        return ["no baseline stored: run `python -m evaluation baseline`"], []
    old_cases = {c["id"] for c in baseline.get("cases", [])}
    new_cases = {c["id"] for c in current.get("cases", [])}
    same_cases = old_cases == new_cases
    a: dict[str, Any] = {}
    b: dict[str, Any] = {}
    _flatten("", _by_case(baseline), a)
    _flatten("", _by_case(current), b)
    diffs, regressions = [], []
    if not same_cases:
        diffs.append(f"case set changed: added {sorted(new_cases - old_cases)}, removed {sorted(old_cases - new_cases)}; aggregate metrics are not comparable")
    for key in sorted(set(a) | set(b)):
        if a.get(key) == b.get(key):
            continue
        line = f"{key}: {a.get(key, '<absent>')} -> {b.get(key, '<absent>')}"
        diffs.append(line)
        old, new = a.get(key), b.get(key)
        numeric = isinstance(old, (int, float)) and isinstance(new, (int, float))
        if key.startswith("cases."):
            if key.split(".")[1] in old_cases & new_cases and _case_regression(key, old, new):
                regressions.append(line)
        elif same_cases and key in WORSE_WHEN_LOWER and numeric and new < old:
            regressions.append(line)
        elif same_cases and key in WORSE_WHEN_HIGHER and (numeric and new > old or (old is None and new is not None and key.endswith("mean"))):
            regressions.append(line)
    return diffs, regressions
