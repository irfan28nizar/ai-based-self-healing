"""TOML scenario loader."""
from __future__ import annotations

import tomllib
from pathlib import Path

from simulator.scenario import Approval, ControllerChange, FaultEvent, MonitoringEvent, Scenario

SCENARIO_DIR = Path(__file__).parent / "scenarios"
_KNOWN = {
    "name", "description", "topology", "duration_seconds", "traffic", "faults",
    "monitoring_faults", "approvals", "controller_changes", "detector", "analyzer",
    "controller", "expect", "known_failure", "finding",
}


class ScenarioError(ValueError):
    pass


def _traffic(raw) -> tuple[tuple[int, float], ...]:
    if raw is None:
        return ((0, 2.0),)
    if isinstance(raw, dict):
        return ((int(raw.get("at", 0)), float(raw["orders_per_second"])),)
    return tuple((int(item.get("at", 0)), float(item["orders_per_second"])) for item in raw)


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
