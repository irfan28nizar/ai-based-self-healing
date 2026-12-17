"""Phase 8 slice 8.4 (rca-rules.3): CPU and memory causes from the learned detector."""
import pytest

from services.root_cause_analyzer import main as rca
from strategy import classify

ML_CPU = {"id": "payment-service:isolation_forest", "service": "payment-service", "score": 0.71, "threshold": 0.65,
          "top_features": [{"feature": "cpu_cores", "value": 0.8, "typical": 0.01, "deviation": 9.0}]}
ML_MEM = {**ML_CPU, "id": "user-service:isolation_forest", "service": "user-service",
          "top_features": [{"feature": "memory_mb", "value": 200.0, "typical": 49.0, "deviation": 30.0}]}
ML_RATE = {**ML_CPU, "top_features": [{"feature": "request_rate", "value": 0.0, "typical": 3.0, "deviation": -2.0}]}
SIGNALS = {"up": {"user-service": 1, "order-service": 1, "payment-service": 1}, "dependency_totals": {}, "dependency_failures": {}, "dependency_p95": {}}


def analyzer(monkeypatch, rule_anomalies, ml_anomalies):
    instance = rca.Analyzer()

    async def read_anomalies():
        return rule_anomalies

    async def collect_signals():
        return SIGNALS

    async def read_ml():
        return ml_anomalies

    monkeypatch.setattr(instance, "read_anomalies", read_anomalies)
    monkeypatch.setattr(instance, "collect_signals", collect_signals)
    monkeypatch.setattr(instance, "read_ml_anomalies", read_ml)
    return instance


@pytest.mark.asyncio
async def test_cpu_and_memory_anomalies_become_resource_diagnoses(monkeypatch):
    instance = analyzer(monkeypatch, [], [ML_CPU, ML_MEM])
    await instance.evaluate()
    codes = {d["service"]: d["hypotheses"][0]["cause_code"] for d in instance.diagnoses}
    assert codes == {"payment-service": "cpu_saturation:payment-service", "user-service": "memory_pressure:user-service"}
    for diagnosis in instance.diagnoses:
        assert diagnosis["hypotheses"][0]["confidence"] == "medium" and diagnosis["rules_version"] == "rca-rules.3"
        assert diagnosis["hypotheses"][0]["evidence"] and diagnosis["missing_evidence"]
    assert {classify(d)[0] for d in instance.diagnoses} == {"cpu", "memory"}
    await instance.close()


@pytest.mark.asyncio
async def test_other_learned_anomalies_and_rule_covered_services_are_left_alone(monkeypatch):
    instance = analyzer(monkeypatch, [{"id": "payment-service:elevated_error_rate", "rule": "elevated_error_rate", "service": "payment-service"}], [ML_CPU, ML_RATE])
    await instance.evaluate()
    assert [d["hypotheses"][0]["cause_code"] for d in instance.diagnoses] == ["insufficient_evidence"]  # rules decide
    instance2 = analyzer(monkeypatch, [], [ML_RATE])
    await instance2.evaluate()
    assert instance2.diagnoses == []
    await instance.close()
    await instance2.close()


@pytest.mark.asyncio
async def test_learned_detector_outage_changes_nothing(monkeypatch):
    instance = rca.Analyzer()
    monkeypatch.setattr(rca, "ML_DETECTOR_URL", "http://127.0.0.1:9")
    assert await instance.read_ml_anomalies() == []
    monkeypatch.setattr(rca, "ML_DETECTOR_URL", "")
    assert await instance.read_ml_anomalies() == []
    await instance.close()
