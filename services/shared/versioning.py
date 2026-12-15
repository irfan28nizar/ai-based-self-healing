"""Rules version stamps (Phase 7, slice 7.2).

Each decision component has a hand-bumped RULES_VERSION that changes whenever its
decision logic changes, and a short hash of its frozen config so a threshold edit
is visible even when the version string is not bumped. Both are stamped on every
anomaly, diagnosis and proposal so a stored incident says which rules produced it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, is_dataclass
from typing import Any


def config_hash(config: Any) -> str:
    """Return an 8-hex-digit hash of a frozen config dataclass (stable across runs)."""
    payload = asdict(config) if is_dataclass(config) else dict(config)
    text = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def stamp(rules_version: str, config: Any) -> dict[str, str]:
    return {"rules_version": rules_version, "config_hash": config_hash(config)}
