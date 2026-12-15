"""TOML scenario loader."""
from __future__ import annotations

import tomllib
from pathlib import Path

from simulator.scenario import Approval, ControllerChange, FaultEvent, MonitoringEvent, Scenario

SCENARIO_DIR = Path(__file__).parent / "scenarios"
_KNOWN = {
    "name", "description", "topology", "duration_seconds", "traffic", "faults",
    "monitoring_faults", "approvals", "controller_changes", "detector", "analyzer",
    "controller", "expect", "known_failure", "finding", "truth",
}

TRUTH_KEYS = {"cause_code", "from", "until", "abstain_ok"}



class ScenarioError(ValueError):
    pass


def _traffic(raw) -> tuple[tuple[int, float], ...]:
    if raw is None:
        return ((0, 2.0),)
    if isinstance(raw, dict):
        return ((int(raw.get("at", 0)), float(raw["orders_per_second"])),)
    return tuple((int(item.get("at", 0)), float(item["orders_per_second"])) for item in raw)


def parse_truth(raw, duration: int) -> tuple[dict, ...]:
    """Validate `[[truth]]` phases: what is actually wrong, and when.

    cause_code is a section 6 code or `none` (no fault; no incident expected).
    `abstain_ok` says that an abstention is a justified answer for this phase
    (for example the fault is undetectable or monitoring is down).
    """
    from services.incident_recorder.main import CAUSE_CODE_PATTERN

    phases = []
    last_from = -1
    for item in raw or []:
        unknown = set(item) - TRUTH_KEYS
        if unknown:
            raise ScenarioError(f"unknown truth keys: {sorted(unknown)}")
        code = item.get("cause_code")
        if code != "none" and not (isinstance(code, str) and CAUSE_CODE_PATTERN.match(code) and code != "unknown"):
            raise ScenarioError(f"truth cause_code {code!r} is not in the vocabulary")
        start = int(item["from"])
        end = int(item.get("until", duration))
        if not 0 <= start < end <= duration:
            raise ScenarioError(f"truth window {start}-{end} must lie within 0-{duration}")
        if start < last_from:
            raise ScenarioError("truth phases must be in time order")
        last_from = start
        phases.append({"cause_code": code, "from": start, "until": end, "abstain_ok": bool(item.get("abstain_ok", False))})
    return tuple(phases)


def parse_scenario(data: dict) -> Scenario:
    unknown = set(data) - _KNOWN
    if unknown:
        raise ScenarioError(f"unknown scenario keys: {sorted(unknown)}")
    try:
        return Scenario(
            name=data["name"],
            duration_seconds=int(data["duration_seconds"]),
            topology=data.get("topology", "self_healing_demo.v1"),
            traffic=_traffic(data.get("traffic")),
            faults=tuple(
                FaultEvent(int(f["at"]), f["service"], f["mode"], f.get("delay_seconds"))
                for f in data.get("faults", [])
            ),
            monitoring_faults=tuple(
                MonitoringEvent(int(m["at"]), m["kind"], bool(m.get("active", True)))
                for m in data.get("monitoring_faults", [])
            ),
            approvals=tuple(Approval(int(a["at"]), a.get("proposal", "first")) for a in data.get("approvals", [])),
            controller_changes=tuple(
                ControllerChange(int(c["at"]), c.get("kill_switch")) for c in data.get("controller_changes", [])
            ),
            detector=dict(data.get("detector", {})),
            analyzer=dict(data.get("analyzer", {})),
            controller=dict(data.get("controller", {})),
            expect=dict(data.get("expect", {})),
            truth=parse_truth(data.get("truth"), int(data["duration_seconds"])),
            description=data.get("description", ""),
            known_failure=data.get("known_failure"),
            finding=data.get("finding", ""),
        )
    except KeyError as error:
        raise ScenarioError(f"scenario is missing field {error}") from error


def load_scenario(path: str | Path) -> Scenario:
    with open(path, "rb") as handle:
        return parse_scenario(tomllib.load(handle))


def load_all(directory: str | Path = SCENARIO_DIR) -> list[Scenario]:
    scenarios = [load_scenario(p) for p in sorted(Path(directory).glob("*.toml"))]
    names = [s.name for s in scenarios]
    if len(names) != len(set(names)):
        raise ScenarioError("duplicate scenario names")
    return scenarios
