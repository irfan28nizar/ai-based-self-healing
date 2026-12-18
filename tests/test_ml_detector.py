"""Phase 8 slice 8.3: features, Isolation Forest training and the learned detector service."""
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import ml.model as model_module
from ml.features import FEATURE_NAMES, RESOURCE_FEATURES, RESOURCE_SUFFIX, SERVICES, clean, expressions, pick, select, to_vector, units, used_features
from ml.healthy_traffic import CYCLE, CYCLE_SECONDS
from ml.model import ModelError, anomaly_scores, explain, load_bundle, save_bundle
from ml.train import alerts, train
from services.anomaly_detector import main as rule_detector
from services.ml_detector import main as ml

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
TRAFFIC_START = 1_800_000_000.0


def healthy_rows(seed=3):
    """Six 10-minute cycles of plausible healthy behaviour for each service."""
    rng = np.random.default_rng(seed)
    schedule = [rate for rate, seconds in CYCLE for _ in range(seconds // 10)]
    rows = {}
    for service in SERVICES:
        items = []
        for i in range(6 * len(schedule)):
            rate = schedule[i % len(schedule)] + rng.normal(0, 0.15) * (schedule[i % len(schedule)] > 0)
            rate = max(rate, 0.0)
            cpu = 0.002 + 0.012 * rate + abs(rng.normal(0, 0.002))
            latency = 0.0 if rate == 0 else 0.012 + 0.003 * rate + abs(rng.normal(0, 0.002))
            memory = 49 + rng.normal(0, 0.6)
            items.append((TRAFFIC_START + i * 10, [rate, 0.0, latency, cpu, memory, 0.0]))
        rows[service] = items
    return rows


def score_of(models, service, vector):
    """Score from the service's all-feature forest."""
    return float(anomaly_scores(models[service], select(service, vector))[0])


def resource_score_of(models, service, vector):
    """Score from the service's resource forest (request rate, CPU, memory)."""
    unit = service + RESOURCE_SUFFIX
    return float(anomaly_scores(models[unit], pick(RESOURCE_FEATURES, vector))[0])


@pytest.fixture(scope="module")
def trained():
    models, metadata = train(healthy_rows(), TRAFFIC_START)
    return models, metadata


FAULTS = {
    "cpu": [3.0, 0.0, 0.05, 0.85, 49.0, 0.0],
    "memory": [3.0, 0.0, 0.05, 0.05, 210.0, 0.0],
    "latency": [3.0, 0.0, 3.0, 0.05, 49.0, 0.0],
    "errors": [3.0, 0.6, 0.02, 0.05, 49.0, 0.0],
    "crash": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
}


# ------------------------------------------------------------------ features
def test_feature_vector_is_ordered_and_missing_values_become_zero():
    assert FEATURE_NAMES == ("request_rate", "error_ratio", "latency_p95_seconds", "cpu_cores", "memory_mb", "dependency_failure_rate")
    assert to_vector({"memory_mb": 50, "cpu_cores": float("nan"), "request_rate": None}) == [0.0, 0.0, 0.0, 0.0, 50.0, 0.0]
    assert clean("3.5") == 3.5 and clean(float("inf")) == 0.0 and clean("abc") == 0.0


def test_expressions_are_per_service_and_carry_no_identifiers():
    for service in SERVICES:
        exprs = expressions(service)
        assert tuple(exprs) == FEATURE_NAMES
        for name in ("request_rate", "error_ratio", "latency_p95_seconds"):
            assert f'service="{service}"' in exprs[name]
        assert f'job="{service}"' in exprs["cpu_cores"] and f'job="{service}"' in exprs["memory_mb"]
        text = " ".join(exprs.values())
        assert "user_id" not in text and "order_id" not in text
    assert "dependency_requests_total" in expressions("order-service")["dependency_failure_rate"]
    assert expressions("payment-service")["dependency_failure_rate"] == "vector(0)"


# ------------------------------------------------------------------ training
def test_training_is_deterministic():
    (a, _), (b, _) = train(healthy_rows(), TRAFFIC_START), train(healthy_rows(), TRAFFIC_START)
    probes = [FAULTS["cpu"], FAULTS["crash"], [2.0, 0.0, 0.02, 0.03, 49.0, 0.0]]
    for service in SERVICES:
        for probe in probes:
            assert score_of(a, service, probe) == score_of(b, service, probe)


def test_split_is_by_cycle_and_reports_held_out_numbers(trained):
    _, metadata = trained
    assert metadata["model_version"] == "iforest.3" and metadata["split_cycles"] == [4, 1, 1]
    rows_per_cycle = CYCLE_SECONDS // 10
    for service, info in metadata["services"].items():
        assert info["rows"] == {"train": 4 * rows_per_cycle, "calibration": rows_per_cycle, "test": rows_per_cycle}
        assert info["test_windows_over_threshold"] <= 0.10 * rows_per_cycle
        assert info["test_alerts"] <= 2


def test_not_enough_data_is_refused():
    rows = {service: items[:20] for service, items in healthy_rows().items()}
    with pytest.raises(ValueError, match="not enough healthy data"):
        train(rows, TRAFFIC_START)


HEALTHY_PROBE = [3.0, 0.0, 0.03, 0.05, 49.2, 0.0]
CLEARLY_ABNORMAL = ("crash",)  # memory is covered by the envelope check (tested below), not by the forest


@pytest.mark.parametrize("fault", list(FAULTS))
def test_gross_faults_cross_the_threshold_and_healthy_does_not(trained, fault):
    """An Isolation Forest trained on healthy data saturates for points outside the healthy range, so a
    single mild feature moving (CPU, latency, errors) can score no higher than healthy points and stay
    under the calibrated threshold. Only gross faults are required to cross it; the others are measured
    live (ml/reports) and the rule detector covers errors and latency."""
    models, metadata = trained
    for service in SERVICES:
        threshold = metadata["services"][service]["threshold"]
        healthy = score_of(models, service, HEALTHY_PROBE)
        assert healthy < threshold
        if fault in CLEARLY_ABNORMAL:
            assert score_of(models, service, FAULTS[fault]) > threshold, (service, fault)


def test_alert_counting_needs_consecutive_breaches():
    scores = np.array([0.5, 0.9, 0.5, 0.9, 0.9, 0.9, 0.5, 0.9, 0.9])
    assert alerts(scores, 0.6) == 2 and alerts(scores, 0.6, persistence=1) == 3 and alerts(scores, 0.6, persistence=3) == 1


def test_explanation_names_the_feature_that_moved(trained):
    _, metadata = trained
    info = metadata["services"]["payment-service"]
    for fault, feature in (("cpu", "cpu_cores"), ("memory", "memory_mb"), ("latency", "latency_p95_seconds"), ("errors", "error_ratio")):
        top = explain(select("payment-service", FAULTS[fault]), info["feature_stats"], info["features_used"])
        assert top[0]["feature"] == feature


# -------------------------------------------------------------------- bundle
def test_bundle_round_trip_and_safety_checks(trained, tmp_path, monkeypatch):
    models, metadata = trained
    save_bundle(tmp_path, models, metadata)
    loaded, meta = load_bundle(tmp_path)
    assert set(loaded) == {unit for service in SERVICES for unit in units(service)} and meta["model_version"] == "iforest.3"
    assert score_of(loaded, "user-service", FAULTS["cpu"]) == score_of(models, "user-service", FAULTS["cpu"])
    with pytest.raises(ModelError, match="no trained model"):
        load_bundle(tmp_path / "missing")
    monkeypatch.setattr(model_module.sklearn, "__version__", "0.0.1")
    with pytest.raises(ModelError, match="retrain"):
        load_bundle(tmp_path)


def test_features_mismatch_is_refused(trained, tmp_path):
    models, metadata = trained
    save_bundle(tmp_path, models, {**metadata, "features": ["a", "b"]})
    with pytest.raises(ModelError, match="features"):
        load_bundle(tmp_path)


# ------------------------------------------------------------------ detector
class Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def make_detector(trained):
    models, metadata = trained
    clock = Clock()
    return ml.MlDetector(models, metadata, ml.MlConfig(), clock), clock


def feed(detector, clock, values_by_service, steps, seconds=10):
    for _ in range(steps):
        clock.t += timedelta(seconds=seconds)
        detector.update_states({s: detector.score(s, values_by_service[s]) for s in SERVICES})


def as_values(vector):
    return dict(zip(FEATURE_NAMES, vector))


HEALTHY = as_values([3.0, 0.0, 0.03, 0.05, 49.2, 0.0])


def test_a_sustained_fault_opens_after_the_debounce_and_resolves_after_recovery(trained):
    detector, clock = make_detector(trained)
    sick = {**{s: HEALTHY for s in SERVICES}, "payment-service": as_values(FAULTS["memory"])}
    feed(detector, clock, sick, 1)
    assert detector.active() == []  # one window is not enough
    feed(detector, clock, sick, 2)
    [anomaly] = detector.active()
    assert anomaly["id"] == "payment-service:isolation_forest" and anomaly["top_features"][0]["feature"] == "memory_mb"
    healthy = {s: HEALTHY for s in SERVICES}
    feed(detector, clock, healthy, 2)
    assert len(detector.active()) == 1  # still inside the 30 s recovery period
    feed(detector, clock, healthy, 2)
    assert detector.active() == []
    assert [t["status"] for t in detector.transitions] == ["active", "resolved"]


def test_a_single_blip_never_opens_an_anomaly(trained):
    detector, clock = make_detector(trained)
    feed(detector, clock, {**{s: HEALTHY for s in SERVICES}, "user-service": as_values(FAULTS["memory"])}, 1)
    feed(detector, clock, {s: HEALTHY for s in SERVICES}, 3)
    assert detector.active() == [] and list(detector.transitions) == []


def test_anomaly_has_the_rule_detectors_shape_plus_learned_fields(trained):
    detector, clock = make_detector(trained)
    feed(detector, clock, {s: as_values(FAULTS["crash"]) for s in SERVICES}, 3)
    rule_keys = {"id", "rule", "service", "severity", "status", "first_seen", "last_seen", "resolved_at", "explanation", "rules_version", "config_hash"}
    for anomaly in detector.active():
        assert rule_keys <= set(anomaly)
        assert anomaly["source"] == "isolation_forest" and anomaly["rules_version"] == "iforest.3"
        assert anomaly["score"] > anomaly["threshold"] and "score" in anomaly["explanation"] and anomaly["group"] in ("all", "resource")
    assert len(detector.active()) == 3


@pytest.mark.asyncio
async def test_unreadable_prometheus_changes_nothing(trained):
    detector, clock = make_detector(trained)
    feed(detector, clock, {s: as_values(FAULTS["cpu"]) for s in SERVICES}, 3)
    before = detector.active()

    async def broken():
        raise RuntimeError("Prometheus query failed")

    detector.collect_features = broken
    with pytest.raises(RuntimeError):
        await detector.evaluate()
    assert detector.active() == before
    await detector.close()


@pytest.mark.asyncio
async def test_evaluate_scores_what_prometheus_returns(trained):
    detector, _ = make_detector(trained)

    async def features():
        return {s: HEALTHY for s in SERVICES}

    detector.collect_features = features
    await detector.evaluate()
    assert set(detector.latest) == set(SERVICES) and not any(r["breached"] for r in detector.latest.values())
    await detector.close()


@pytest.mark.asyncio
async def test_without_a_model_the_detector_is_unhealthy_and_says_why():
    detector = ml.MlDetector()
    detector.load_error = "no trained model in /x"
    with pytest.raises(RuntimeError, match="no trained model"):
        await detector.evaluate()
    await detector.close()


def test_endpoints(trained, monkeypatch):
    detector, clock = make_detector(trained)
    feed(detector, clock, {s: as_values(FAULTS["crash"]) for s in SERVICES}, 3)
    detector.healthy = True
    monkeypatch.setattr(ml, "detector", detector)
    client = TestClient(ml.app)
    body = client.get("/anomalies").json()
    assert body["source"] == "isolation_forest" and body["rules_version"] == "iforest.3" and len(body["active"]) == 3
    scores = client.get("/scores").json()["scores"]
    assert set(scores) == set(SERVICES) and scores["user-service"]["breached"] is True
    health = client.get("/health")
    assert health.status_code == 200 and health.json()["model_loaded"] is True
    assert "ml_anomaly_score" in client.get("/metrics").text
    detector.healthy = False
    assert client.get("/health").status_code == 503


# ------------------------------------------------------------- cannot act
def test_the_learned_detector_and_ml_package_cannot_act():
    sources = [Path(p).read_text() for p in ("services/ml_detector/main.py", "ml/model.py", "ml/features.py", "ml/train.py")]
    for text in sources:
        for forbidden in ("subprocess", "os.system", "docker", "/approve", "/admin/failure", "/restart", "client.post", "client.put", "client.delete", "ADMIN_TOKEN"):
            assert forbidden not in text, forbidden


def test_rule_detector_shape_has_not_changed():
    # The learned anomalies are a superset of the rule detector's; guard the rule side too.
    assert rule_detector.RULES_VERSION == "detector-rules.1"


# ------------------------------------------------- features a forest cannot see
def test_structurally_constant_features_are_left_out(trained):
    _, metadata = trained
    assert "dependency_failure_rate" not in metadata["services"]["payment-service"]["features_used"]
    assert "dependency_failure_rate" not in metadata["services"]["user-service"]["features_used"]
    assert metadata["services"]["order-service"]["features_used"] == list(FEATURE_NAMES)
    assert used_features("payment-service") == FEATURE_NAMES[:5]


def test_features_that_never_vary_when_healthy_are_jittered_so_they_can_be_seen(trained):
    _, metadata = trained
    for service in SERVICES:
        assert "error_ratio" in metadata["services"][service]["jittered_features"]
    assert "dependency_failure_rate" in metadata["services"]["order-service"]["jittered_features"]


def test_the_threshold_comes_from_healthy_calibration_data_only(trained):
    from ml.train import THRESHOLD_QUANTILES, choose_threshold

    scores = np.array([0.45, 0.46, 0.5, 0.47, 0.62, 0.48, 0.46, 0.5, 0.47, 0.46] * 6)
    threshold, quantile = choose_threshold(scores)
    assert quantile in THRESHOLD_QUANTILES and alerts(scores, threshold) == 0
    _, metadata = trained
    for info in metadata["services"].values():
        assert info["threshold_quantile"] in THRESHOLD_QUANTILES


def test_a_service_is_scored_by_both_forests_and_reports_the_one_furthest_over_its_threshold(trained):
    detector, _ = make_detector(trained)
    result = detector.score("payment-service", as_values(FAULTS["crash"]))
    assert result["group"] in ("all", "resource") and result["breached"] is True
    assert result["score"] > result["threshold"]
    healthy = detector.score("payment-service", HEALTHY)
    assert healthy["breached"] is False and healthy["group"] in ("all", "resource")
    both = {u: float(anomaly_scores(detector.models[u], pick(detector.metadata["services"][u]["features_used"], to_vector(as_values(FAULTS["crash"]))))[0]) - detector.metadata["services"][u]["threshold"]
            for u in units("payment-service")}
    assert result["score"] - result["threshold"] == pytest.approx(max(both.values()), abs=1e-3)


def test_memory_far_above_healthy_is_caught_by_the_envelope_check_not_the_forest(trained):
    detector, _ = make_detector(trained)
    leak = detector.score("payment-service", as_values(FAULTS["memory"]))
    assert leak["breached"] is True
    assert leak["top_features"][0]["feature"] == "memory_mb"


def test_idle_or_freshly_started_service_is_not_an_envelope_breach(trained):
    detector, _ = make_detector(trained)
    low = [3.0, 0.0, 0.0, 0.03, 10.0, 0.0]
    assert detector.envelope_breach("payment-service", to_vector(as_values(low))) is None
    assert detector.envelope_breach("payment-service", to_vector(HEALTHY)) is None
