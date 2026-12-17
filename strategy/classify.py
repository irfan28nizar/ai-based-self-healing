"""Turn an analyzer diagnosis into a fault class and the service the fault is in."""
from __future__ import annotations

from typing import Any

SERVICES = ("user-service", "order-service", "payment-service")


def classify(diagnosis: dict[str, Any]) -> tuple[str, str] | None:
    """Return (fault_class, faulty_service), or None when the diagnosis names no known fault.

    Only the leading hypothesis is used. A target that is down is a crash; a dependency that is
    failing or slow is read from its evidence (a failure ratio means errors, a latency signal alone
    means latency); resource causes come from the learned detector.
    """
    hypotheses = diagnosis.get("hypotheses") or []
    if not hypotheses:
        return None
    leading = hypotheses[0]
    code = leading.get("cause_code") or ""
    kind, _, target = code.partition(":")
    if target not in SERVICES:
        return None
    if kind in ("dependency_unavailable", "target_unavailable"):
        return "crash", target
    if kind == "cpu_saturation":
        return "cpu", target
    if kind == "memory_pressure":
        return "memory", target
    if kind == "dependency_degraded":
        signals = {item.get("signal") for item in leading.get("evidence") or []}
        failing = any("failure ratio" in (signal or "") for signal in signals)
        slow = "dependency p95 latency" in signals
        if slow and not failing:
            return "latency", target
        return "dependency" if diagnosis.get("service") != target else "error", target
    return None
