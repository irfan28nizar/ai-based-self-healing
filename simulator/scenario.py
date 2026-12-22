"""Scenario definition (the TOML loader arrives in slice 6.3)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class FaultEvent:
    at: int
    service: str  # topology key: user | order | payment
    mode: str  # unavailable | error | slow | clear | target_down | target_up
    delay_seconds: float | None = None


@dataclass(frozen=True)
class MonitoringEvent:
    at: int
    kind: str  # prometheus_down | detector_down | analyzer_down
    active: bool = True


@dataclass(frozen=True)
class Approval:
    """Scripted stand-in for the human: approve the first pending proposal."""

    at: int
    proposal: str = "first"


@dataclass(frozen=True)
class ControllerChange:
    """Runtime change to the controller (for example flipping the kill switch)."""

    at: int
    kill_switch: bool | None = None


@dataclass(frozen=True)
class Scenario:
    name: str
    duration_seconds: int
    topology: str = "self_healing_demo.v1"
    traffic: tuple[tuple[int, float], ...] = ((0, 2.0),)
    faults: tuple[FaultEvent, ...] = ()
    monitoring_faults: tuple[MonitoringEvent, ...] = ()
    approvals: tuple[Approval, ...] = ()
    controller_changes: tuple[ControllerChange, ...] = ()
    detector: dict[str, Any] = field(default_factory=dict)
    analyzer: dict[str, Any] = field(default_factory=dict)
    controller: dict[str, Any] = field(default_factory=dict)
    expect: dict[str, Any] = field(default_factory=dict)
    # Ground truth for evaluation (Phase 7): one dict per phase, see loader.parse_truth.
    truth: tuple[dict[str, Any], ...] = ()
    description: str = ""
    # Set when the expectation is known to fail today (for example a Phase 5
    # defect from MASTER_ROADMAP.md section 5A, F1-F12). A known failure that starts passing
    # is reported as "unexpected_pass" so the marker gets removed deliberately.
    known_failure: str | None = None
    finding: str = ""
