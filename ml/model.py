"""Isolation Forest models, two per service: all features and a small resource forest (Phase 8, slice 8.3, decisions D20 and D22).

An Isolation Forest learns what normal looks like and scores how easy a new point is to
isolate from it. We report ``anomaly_score = -score_samples``: about 0.4 to 0.5 for ordinary
points and rising towards 1 for outliers. It is scale-free per feature, so no scaler is
needed. Models are trained only on healthy data and only offline; the running detector never
retrains. The saved bundle records everything needed to say which model raised an anomaly.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import IsolationForest

from ml.features import FEATURE_NAMES

MODEL_VERSION = "iforest.2"
N_ESTIMATORS = 200
SEED = 7


class ModelError(RuntimeError):
    """The saved model cannot be used safely (missing, or built with another scikit-learn)."""


def fit(X: np.ndarray, seed: int = SEED, n_estimators: int = N_ESTIMATORS) -> IsolationForest:
    model = IsolationForest(n_estimators=n_estimators, max_samples="auto", contamination="auto", random_state=seed)
    return model.fit(np.asarray(X, dtype=float))


def anomaly_scores(model: IsolationForest, X: Any) -> np.ndarray:
    return -model.score_samples(np.atleast_2d(np.asarray(X, dtype=float)))


def feature_stats(X: np.ndarray) -> dict[str, list[float]]:
    """Median and a robust scale (1.4826 * MAD, with a floor) of each healthy feature."""
    X = np.asarray(X, dtype=float)
    median = np.median(X, axis=0)
    mad = np.median(np.abs(X - median), axis=0)
    scale = np.maximum(1.4826 * mad, np.maximum(0.1 * np.abs(median), 0.01))
    return {"median": median.round(6).tolist(), "scale": scale.round(6).tolist()}


def explain(vector: Any, stats: dict[str, list[float]], names: tuple[str, ...] | list[str] = FEATURE_NAMES, k: int = 2) -> list[dict[str, float | str]]:
    """The k features that deviate most from healthy, as a robust z-score. Display only."""
    x = np.asarray(vector, dtype=float)
    z = (x - np.asarray(stats["median"])) / np.asarray(stats["scale"])
    order = np.argsort(-np.abs(z))[:k]
    return [
        {
            "feature": names[i],
            "value": round(float(x[i]), 4),
            "typical": round(float(stats["median"][i]), 4),
            "deviation": round(float(z[i]), 1),
        }
        for i in order
        if abs(z[i]) > 0
    ]


def save_bundle(directory: Path, models: dict[str, IsolationForest], metadata: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    joblib.dump(models, directory / "model.joblib", compress=3)
    (directory / "metadata.json").write_text(json.dumps(metadata, indent=2, sort_keys=True) + "\n")


def load_bundle(directory: Path) -> tuple[dict[str, IsolationForest], dict[str, Any]]:
    """Load the models and metadata. Refuses a model built with another scikit-learn."""
    meta_path, model_path = directory / "metadata.json", directory / "model.joblib"
    if not meta_path.exists() or not model_path.exists():
        raise ModelError(f"no trained model in {directory}")
    metadata = json.loads(meta_path.read_text())
    if metadata.get("sklearn_version") != sklearn.__version__:
        raise ModelError(
            f"model was trained with scikit-learn {metadata.get('sklearn_version')}, this is {sklearn.__version__}; retrain"
        )
    if metadata.get("features") != list(FEATURE_NAMES):
        raise ModelError("model features do not match ml/features.py; retrain")
    # joblib files are pickles: only ever load a model file that this repository produced.
    return joblib.load(model_path), metadata
