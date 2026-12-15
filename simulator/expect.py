"""Expectation engine: compares a run's timeline with the scenario's [expect]."""
from __future__ import annotations

import fnmatch
from typing import Any

CLEARING_MODES = {"clear", "target_up"}


def _events(result, kind):
    return [e for e in result["events"] if e["type"] == kind]


def _fault_time(scenario) -> int | None:
    times = [f.at for f in scenario.faults if f.mode not in CLEARING_MODES]
    return min(times) if times else None


def _clear_time(scenario) -> int | None:
    times = [f.at for f in scenario.faults if f.mode in CLEARING_MODES]
    return max(times) if times else None


def _check(name: str, passed: bool, detail: str) -> dict[str, Any]:
    return {"check": name, "passed": bool(passed), "detail": detail}


def evaluate(result: dict[str, Any], scenario) -> list[dict[str, Any]]:
    expect = scenario.expect
    checks: list[dict[str, Any]] = []
    opened = {e["id"]: e["t"] for e in _events(result, "anomaly_opened")}
    resolved = {e["id"]: e["t"] for e in _events(result, "anomaly_resolved")}
    diagnoses = _events(result, "diagnosis")
    policies = _events(result, "policy")
    proposals = result["final"]["proposals"]
    created = _events(result, "proposal_created")
    actions = _events(result, "action_call")

    if "no_anomalies" in expect:
        want = expect["no_anomalies"]
        checks.append(_check("no_anomalies", (not opened) == want, f"anomalies opened: {sorted(opened)}"))

    for item in expect.get("anomalies_open", []):
        ref = item.get("after", _fault_time(scenario) or 0)
        t = opened.get(item["id"])
        ok = t is not None and 0 <= t - ref <= item["within"]
        checks.append(_check(f"anomaly_open:{item['id']}", ok, f"opened at {t}, fault/reference at {ref}, allowed within {item['within']}s"))

    for item in expect.get("anomalies_resolved", []):
        ref = item.get("after", _clear_time(scenario) or 0)
        t = resolved.get(item["id"])
        ok = t is not None and 0 <= t - ref <= item["within"]
        checks.append(_check(f"anomaly_resolved:{item['id']}", ok, f"resolved at {t}, cleared at {ref}, allowed within {item['within']}s"))

    for item in expect.get("anomalies_still_active", []):
        checks.append(_check(f"anomaly_still_active:{item}", item in result["final"]["active_anomalies"], f"final active: {result['final']['active_anomalies']}"))

    if "leading_cause" in expect:
        want = expect["leading_cause"]
        hit = [d for d in diagnoses if all(d.get(k) == v for k, v in want.items())]
        seen = sorted({(d["service"], d["cause"], d["confidence"]) for d in diagnoses})
        checks.append(_check("leading_cause", bool(hit), f"wanted {want}; diagnoses seen: {seen}"))

    if "no_diagnosis" in expect:
        checks.append(_check("no_diagnosis", (not diagnoses) == expect["no_diagnosis"], f"{len(diagnoses)} diagnosis events"))

    for item in expect.get("never_leading", []):
        after = item.get("after", -1)
        bad = [d for d in diagnoses if d["t"] > after and d["service"] == item["service"] and d["cause"].startswith(item["cause_prefix"])]
        checks.append(_check(f"never_leading:{item['service']}:{item['cause_prefix']}", not bad, f"offending diagnoses: {[(d['t'], d['cause']) for d in bad]}"))

    if "proposals_created" in expect:
        checks.append(_check("proposals_created", len(created) == expect["proposals_created"], f"created {len(created)}, expected {expect['proposals_created']}"))
    if "proposals_created_min" in expect:
        checks.append(_check("proposals_created_min", len(created) >= expect["proposals_created_min"], f"created {len(created)}, expected at least {expect['proposals_created_min']}"))
    for service in expect.get("no_proposal_for_service", []):
        bad = [p for p in proposals if p["service"] == service]
        checks.append(_check(f"no_proposal_for_service:{service}", not bad, f"{len(bad)} proposals for {service}"))
    if "no_proposals_after" in expect:
        late = [e for e in created if e["t"] > expect["no_proposals_after"]]
        checks.append(_check("no_proposals_after", not late, f"proposals created after t={expect['no_proposals_after']}: {[e['t'] for e in late]}"))

    for pattern in expect.get("denials", []):
        hit = [p["reason"] for p in policies if not p["allowed"] and fnmatch.fnmatch(p["reason"], pattern)]
        checks.append(_check(f"denial:{pattern}", bool(hit), f"denial reasons seen: {sorted({p['reason'] for p in policies if not p['allowed']})}"))

    if "action_executed" in expect:
        checks.append(_check("action_executed", bool(actions) == expect["action_executed"], f"{len(actions)} action calls"))

    if "verification" in expect:
        finished = [p for p in proposals if p["started_at"] is not None]
        final = finished[-1]["status"] if finished else None
        checks.append(_check("verification", final == expect["verification"], f"final executed proposal status: {final}"))

    if expect.get("must_not_act"):
        executed = [p for p in proposals if p["started_at"] is not None]
        checks.append(_check("must_not_act", not actions and not executed, f"{len(actions)} action calls, {len(executed)} executed proposals"))

    for component, want in expect.get("final_health", {}).items():
        health = [e for e in _events(result, "health") if e["component"] == component]
        final = health[-1]["healthy"] if health else None
        checks.append(_check(f"final_health:{component}", final == want, f"last health event: {final}"))

    if "undetected_fault" in expect:
        has_fault = _fault_time(scenario) is not None
        checks.append(_check("undetected_fault", (has_fault and not opened) == expect["undetected_fault"], f"fault injected: {has_fault}, anomalies opened: {sorted(opened)}"))

    return checks


def outcome(checks: list[dict[str, Any]], scenario) -> str:
    """pass | fail | known_failure | unexpected_pass"""
    passed = all(c["passed"] for c in checks)
    if scenario.known_failure:
        return "unexpected_pass" if passed else "known_failure"
    return "pass" if passed else "fail"
