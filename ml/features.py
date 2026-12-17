"""The learned detector's feature vector (Phase 8, slice 8.3).

One vector per service per evaluation: six numbers that describe how the service is
behaving right now. The same PromQL is used to build the training data (range queries)
and to score live (instant queries), so training and serving cannot drift apart.
No request bodies, user or order identifiers: only counts, ratios, seconds, cores and MB.
"""
from __future__ import annotations

import math
from typing import Any

SERVICES = ("user-service", "order-service", "payment-service")
FEATURE_NAMES = (
    "request_rate",  # requests per second
    "error_ratio",  # share of those requests that were 5xx
    "latency_p95_seconds",
    "cpu_cores",  # CPU seconds per second used by the process
    "memory_mb",  # resident memory
    "dependency_failure_rate",  # failed calls to dependencies per second (order-service only)
)
# A feature that cannot vary for a service is left out of its model: the dependency failure
# rate exists only for order-service (the other two services make no outgoing calls).
UNUSED = {"user-service": ("dependency_failure_rate",), "payment-service": ("dependency_failure_rate",)}
WINDOW = "30s"


def used_features(service: str) -> tuple[str, ...]:
    return tuple(name for name in FEATURE_NAMES if name not in UNUSED.get(service, ()))


def select(service: str, vector: list[float]) -> list[float]:
    """The part of a full feature vector that this service's model uses."""
    return [value for name, value in zip(FEATURE_NAMES, vector) if name in used_features(service)]


# A second, smaller forest per service looks only at load and resources. In the all-feature forest a
# CPU or memory outlier is diluted by the other features and, because scores saturate outside the
# healthy range, a large CPU burn can score no higher than a small one. With three features the
# outlier is a larger share of what the trees split on. Each forest has its own healthy-only threshold.
RESOURCE_FEATURES = ("request_rate", "cpu_cores", "memory_mb")
RESOURCE_SUFFIX = "#resource"


def units(service: str) -> tuple[str, ...]:
    """The model keys for a service: the all-feature forest and the resource forest."""
    return (service, service + RESOURCE_SUFFIX)


def unit_service(unit: str) -> str:
    return unit.removesuffix(RESOURCE_SUFFIX)


def unit_features(unit: str) -> tuple[str, ...]:
    return RESOURCE_FEATURES if unit.endswith(RESOURCE_SUFFIX) else used_features(unit)


def pick(names: tuple[str, ...] | list[str], vector: list[float]) -> list[float]:
    """The values of the named features, in the given order, from a full feature vector."""
    by_name = dict(zip(FEATURE_NAMES, vector))
    return [by_name[name] for name in names]


def expressions(service: str, window: str = WINDOW) -> dict[str, str]:
    """PromQL for each feature of one service. A missing series is filled with 0 later."""
    http = f'service="{service}"'
    requests = f"sum(rate(http_requests_total{{{http}}}[{window}]))"
    errors = f'sum(rate(http_requests_total{{{http},status_code=~"5.."}}[{window}]))'
    if service == "order-service":
        dependency = (
            'sum(rate(dependency_requests_total{caller="order-service",'
            f'outcome=~"http_error|timeout|connection_error"}}[{window}])) or vector(0)'
        )
    else:
        dependency = "vector(0)"
    return {
        "request_rate": f"{requests} or vector(0)",
        "error_ratio": f"(({errors} or vector(0)) / ({requests} > 0)) or vector(0)",
        "latency_p95_seconds": (
            f"histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{{http}}}[{window}])))"
        ),
        "cpu_cores": f'rate(process_cpu_seconds_total{{job="{service}"}}[{window}])',
        "memory_mb": f'process_resident_memory_bytes{{job="{service}"}} / 1048576',
        "dependency_failure_rate": dependency,
    }


def clean(value: Any) -> float:
    """A missing, NaN or infinite value becomes 0.0 (no traffic gives a NaN percentile)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def to_vector(values: dict[str, Any]) -> list[float]:
    return [clean(values.get(name)) for name in FEATURE_NAMES]
