"""In-memory stand-in for Prometheus: counters, scrapes and windowed maths.

Counters are cumulative and sampled only at scrape times. ``increase`` is
last-minus-first sample inside the window (no edge extrapolation, unlike real
Prometheus), so scenarios should assert thresholds and ordering, not exact
counts. A series missing from an earlier sample counts as 0 there.
"""
from __future__ import annotations

import re
from typing import Any, Callable

Labels = tuple[tuple[str, str], ...]


def parse_window(window: str) -> int:
    match = re.fullmatch(r"(\d+)([smh])", window)
    if not match:
        raise ValueError(f"unsupported window {window!r}")
    return int(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]


def _matches(labels: dict[str, str], match: dict[str, Any] | None) -> bool:
    for key, wanted in (match or {}).items():
        value = labels.get(key)
        if callable(wanted):
            if value is None or not wanted(value):
                return False
        elif isinstance(wanted, (set, frozenset, list, tuple)):
            if value not in wanted:
                return False
        elif value != wanted:
            return False
    return True


class MetricStore:
    def __init__(self) -> None:
        self.counters: dict[tuple[str, Labels], float] = {}
        self.observations: dict[tuple[str, Labels], list[tuple[int, float, int]]] = {}
        # (time, counter snapshot, up by job)
        self.samples: list[tuple[int, dict[tuple[str, Labels], float], dict[str, float]]] = []

    @staticmethod
    def _key(metric: str, labels: dict[str, str]) -> tuple[str, Labels]:
        return metric, tuple(sorted(labels.items()))

    def inc(self, metric: str, labels: dict[str, str], amount: float = 1.0) -> None:
        key = self._key(metric, labels)
        self.counters[key] = self.counters.get(key, 0.0) + amount

    def observe(self, metric: str, labels: dict[str, str], t: int, latency: float, count: int = 1) -> None:
        self.observations.setdefault(self._key(metric, labels), []).append((t, latency, count))

    def scrape(self, t: int, up: dict[str, float]) -> None:
        self.samples.append((t, dict(self.counters), dict(up)))

    @property
    def last_scrape_time(self) -> int | None:
        return self.samples[-1][0] if self.samples else None

    def _window_samples(self, window_seconds: int) -> list[tuple[int, dict, dict]]:
        if not self.samples:
            return []
        end = self.samples[-1][0]
        return [s for s in self.samples if end - window_seconds < s[0] <= end]

    def increase_by(
        self,
        metric: str,
        group_by: str,
        window: str,
        match: dict[str, Any] | None = None,
    ) -> dict[str, float]:
        """sum by (group_by) (increase(metric{match}[window])) at the last scrape."""
        in_window = self._window_samples(parse_window(window))
        if len(in_window) < 2:
            return {}
        first, last = in_window[0][1], in_window[-1][1]
        result: dict[str, float] = {}
        for (name, labels), value in last.items():
            if name != metric:
                continue
            label_map = dict(labels)
            if not _matches(label_map, match) or group_by not in label_map:
                continue
            delta = value - first.get((name, labels), 0.0)
            result[label_map[group_by]] = result.get(label_map[group_by], 0.0) + delta
        return result

    def p95_by(
        self,
        metric: str,
        group_by: str,
        window: str,
        match: dict[str, Any] | None = None,
        quantile: float = 0.95,
    ) -> dict[str, float]:
        """Weighted quantile of raw observations inside the window, by label."""
        end = self.last_scrape_time
        if end is None:
            return {}
        start = end - parse_window(window)
        grouped: dict[str, list[tuple[float, int]]] = {}
        for (name, labels), items in self.observations.items():
            if name != metric:
                continue
            label_map = dict(labels)
            if not _matches(label_map, match) or group_by not in label_map:
                continue
            for t, latency, count in items:
                if start < t <= end:
                    grouped.setdefault(label_map[group_by], []).append((latency, count))
        return {key: weighted_quantile(values, quantile) for key, values in grouped.items() if values}

    def up(self) -> dict[str, float]:
        return dict(self.samples[-1][2]) if self.samples else {}


def weighted_quantile(values: list[tuple[float, int]], quantile: float) -> float:
    """Smallest value whose cumulative weight reaches ``quantile`` of the total."""
    ordered = sorted(values)
    total = sum(count for _, count in ordered)
    threshold = quantile * total
    cumulative = 0.0
    for latency, count in ordered:
        cumulative += count
        if cumulative >= threshold:
            return latency
    return ordered[-1][0]
