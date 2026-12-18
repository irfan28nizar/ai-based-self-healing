"""Train the per-service Isolation Forests on healthy data.

    python -m ml.train --data ml/data/healthy.csv --traffic-start <epoch> --out ml/models/iforest.3

Healthy data is split by 10-minute traffic cycle, never at random, so no test window sits
between training windows: cycles 0-3 train the forest, cycle 4 sets the alert threshold,
cycle 5 is held out and only reported. The threshold is the most sensitive quantile of the calibration
scores. Nothing here ever sees a faulty window.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import scipy
import sklearn

from ml.features import FEATURE_NAMES, SERVICES, WINDOW, unit_features, units
from ml.healthy_traffic import CYCLE_SECONDS
from ml.model import MODEL_VERSION, N_ESTIMATORS, SEED, anomaly_scores, feature_stats, fit, save_bundle

DEFAULT_SPLIT = (4, 1, 1)  # train, calibration, test cycles
THRESHOLD_MARGIN = 1.05  # the threshold is never below 1.05 x the highest healthy calibration score
THRESHOLD_QUANTILES = (0.80, 0.85, 0.90, 0.95, 0.97, 0.99, 1.0)
# A feature that never varies in healthy data (error ratio is always 0) gives a forest nothing to
# split on, so a later 60% error ratio would look normal. Such a feature gets a tiny seeded jitter
# in the training rows only; it is recorded in the metadata. Live values are never jittered.
JITTER_WIDTH = 0.01
PERSISTENCE = 2  # consecutive breaching windows that make an alert (the detector uses 20 s = 2 windows)


def read_rows(path: Path) -> dict[str, list[tuple[float, list[float]]]]:
    rows: dict[str, list[tuple[float, list[float]]]] = {s: [] for s in SERVICES}
    with path.open() as handle:
        for record in csv.DictReader(handle):
            rows[record["service"]].append((float(record["timestamp"]), [float(record[name]) for name in FEATURE_NAMES]))
    return {service: sorted(items) for service, items in rows.items()}


def _summary(scores: np.ndarray) -> dict[str, float]:
    if len(scores) == 0:
        return {}
    return {
        "n": int(len(scores)),
        "p50": round(float(np.quantile(scores, 0.5)), 4),
        "p95": round(float(np.quantile(scores, 0.95)), 4),
        "p99": round(float(np.quantile(scores, 0.99)), 4),
        "max": round(float(scores.max()), 4),
    }


def alerts(scores: np.ndarray, threshold: float, persistence: int = PERSISTENCE) -> int:
    """Number of alerts the debounce would raise: runs of at least `persistence` breaches."""
    run = count = 0
    for breached in scores > threshold:
        run = run + 1 if breached else 0
        if run == persistence:
            count += 1
    return count


def choose_threshold(calibration: np.ndarray, quantiles: tuple[float, ...] = THRESHOLD_QUANTILES) -> tuple[float, float]:
    """The most sensitive threshold that raises no debounced alert on healthy calibration data.

    Tries a grid of quantiles from low to high and returns (threshold, quantile) for the first one
    with zero alerts. Uses healthy data only; no fault is ever used to choose it.
    """
    floor = float(calibration.max()) * THRESHOLD_MARGIN
    for q in quantiles:
        threshold = max(float(np.quantile(calibration, q)), floor)
        if alerts(calibration, threshold) == 0:
            return threshold, q
    return floor, 1.0


def train(
    rows: dict[str, list[tuple[float, list[float]]]],
    traffic_start: float,
    split: tuple[int, int, int] = DEFAULT_SPLIT,
    seed: int = SEED,
) -> tuple[dict[str, Any], dict[str, Any]]:
    train_cycles, calib_cycles, _ = split
    models: dict[str, Any] = {}
    services: dict[str, Any] = {}
    work = [(unit, items) for service, items in rows.items() for unit in units(service)]
    for service, items in work:  # `service` is a model key: the service, or "<service>#resource"
        cycle = np.array([int((t - traffic_start) // CYCLE_SECONDS) for t, _ in items])
        names = unit_features(service)
        columns = [FEATURE_NAMES.index(n) for n in names]
        X = np.array([v for _, v in items], dtype=float)[:, columns]
        train_mask = cycle < train_cycles
        calib_mask = (cycle >= train_cycles) & (cycle < train_cycles + calib_cycles)
        test_mask = cycle >= train_cycles + calib_cycles
        if train_mask.sum() < 50 or calib_mask.sum() < 10:
            raise ValueError(f"not enough healthy data for {service}: {train_mask.sum()} train, {calib_mask.sum()} calibration rows")
        X_fit = X[train_mask].copy()
        rng = np.random.default_rng(seed)
        jittered = [names[j] for j in range(X_fit.shape[1]) if np.ptp(X_fit[:, j]) == 0]
        for name in jittered:
            X_fit[:, names.index(name)] = rng.uniform(0.0, JITTER_WIDTH, len(X_fit))
        model = fit(X_fit, seed=seed)
        s_train, s_calib, s_test = (anomaly_scores(model, X[m]) for m in (train_mask, calib_mask, test_mask))
        threshold, quantile = choose_threshold(s_calib)
        models[service] = model
        services[service] = {
            "threshold": round(threshold, 4),
            "threshold_quantile": quantile,
            "features_used": list(names),
            "jittered_features": jittered,
            "rows": {"train": int(train_mask.sum()), "calibration": int(calib_mask.sum()), "test": int(test_mask.sum())},
            "scores": {"train": _summary(s_train), "calibration": _summary(s_calib), "test": _summary(s_test)},
            "test_windows_over_threshold": int((s_test > threshold).sum()),
            "test_alerts": alerts(s_test, threshold) if len(s_test) else None,
            "feature_stats": feature_stats(X[train_mask]),
            "feature_range": {"min": X[train_mask].min(axis=0).round(4).tolist(), "max": X[train_mask].max(axis=0).round(4).tolist()},
        }
    metadata = {
        "model_version": MODEL_VERSION,
        "trained_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "sklearn_version": sklearn.__version__,
        "scipy_version": scipy.__version__,
        "numpy_version": np.__version__,
        "features": list(FEATURE_NAMES),
        "window": WINDOW,
        "algorithm": {"name": "IsolationForest", "n_estimators": N_ESTIMATORS, "contamination": "auto", "random_state": seed},
        "threshold_rule": "lowest grid quantile with zero debounced alerts on healthy calibration cycles, never below 1.05 x the highest calibration score",
        "threshold_grid": list(THRESHOLD_QUANTILES),
        "split_cycles": list(split),
        "cycle_seconds": CYCLE_SECONDS,
        "threshold_rule": "lowest grid quantile with zero debounced alerts on healthy calibration cycles, never below 1.05 x the highest calibration score",
        "threshold_grid": list(THRESHOLD_QUANTILES),
        "persistence_windows": PERSISTENCE,
        "services": services,
    }
    return models, metadata


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="ml/data/healthy.csv")
    parser.add_argument("--traffic-start", type=float, required=True, help="epoch seconds when healthy_traffic started")
    parser.add_argument("--out", default=f"ml/models/{MODEL_VERSION}")
    parser.add_argument("--split", default="4,1,1", help="train,calibration,test 10-minute cycles (e.g. 12,3,3 for three hours)")
    args = parser.parse_args(argv)
    data = Path(args.data)
    models, metadata = train(read_rows(data), args.traffic_start, split=tuple(int(x) for x in args.split.split(",")))
    metadata["data"] = {"path": args.data, "sha256": hashlib.sha256(data.read_bytes()).hexdigest(), "traffic_start": args.traffic_start}
    save_bundle(Path(args.out), models, metadata)
    for service, info in metadata["services"].items():
        print(f"{service}: threshold {info['threshold']}, rows {info['rows']}, test windows over threshold {info['test_windows_over_threshold']}/{info['rows']['test']}, test alerts {info['test_alerts']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
