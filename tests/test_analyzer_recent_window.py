"""F12 (slice 7.5): a fresh failure must not be hidden by healthy traffic from before it."""
import pytest

from services.root_cause_analyzer import main
from tests.test_root_cause_analyzer import anomaly, healthy_signals


def diluted_onset(**overrides):
    """2 m ratio 6/120 = 5% (diluted), but the last 15 s are 6/10 = 60% failures."""
    signals = healthy_signals(
        dependency_totals={"user-service": 120.0, "payment-service": 120.0},
        dependency_failures={"payment-service": 6.0},
        dependency_totals_recent={"user-service": 10.0, "payment-service": 10.0},
        dependency_failures_recent={"payment-service": 6.0},
    )
    signals.update(overrides)
    return signals


def leading(signals, rule="elevated_error_rate"):
    analyzer = main.Analyzer()
    return analyzer.make_diagnosis("order-service", [anomaly(rule=rule)], signals)["hypotheses"][0]


def test_recent_failures_name_the_dependency_instead_of_order_service_local_behavior():
    top = leading(diluted_onset())
    assert top["cause"] == "payment-service is failing or degraded"
    assert top["cause_code"] == "dependency_degraded:payment-service"
    assert top["confidence"] == "medium"
    signals = [e["signal"] for e in top["evidence"]]
    assert "dependency failure ratio (recent)" in signals
    recent = next(e for e in top["evidence"] if e["signal"] == "dependency failure ratio (recent)")
    assert recent["window"] == "15s" and recent["observed"] == 0.6 and "[15s]" in recent["promql"]


def test_without_recent_signals_the_old_behaviour_is_unchanged():
    signals = diluted_onset()
    del signals["dependency_totals_recent"], signals["dependency_failures_recent"]
    assert leading(signals)["cause_code"] == "local_behavior:order-service"


def test_recent_evidence_still_needs_the_configured_minimums():
    few_failures = diluted_onset(dependency_failures_recent={"payment-service": 1.0})
    below_ratio = diluted_onset(dependency_failures_recent={"payment-service": 3.0},
                                dependency_totals_recent={"user-service": 10.0, "payment-service": 10.0})
    too_little_traffic = diluted_onset(dependency_totals_recent={"user-service": 1.0, "payment-service": 1.0},
                                       dependency_failures_recent={"payment-service": 1.0})
    for signals in (few_failures, below_ratio, too_little_traffic):
        assert leading(signals)["cause_code"] == "local_behavior:order-service"


def test_a_dependency_with_no_recent_traffic_is_not_blamed():
    quiet = diluted_onset(dependency_totals_recent={}, dependency_failures_recent={})
    assert leading(quiet)["cause_code"] == "local_behavior:order-service"


def test_target_down_still_outranks_recent_evidence():
    signals = diluted_onset()
    signals["up"] = {**signals["up"], "payment-service": 0.0}
    top = leading(signals)
    assert top["cause_code"] == "dependency_unavailable:payment-service" and top["confidence"] == "high"


def test_the_recent_window_is_part_of_the_config_hash_and_the_rules_are_versioned():
    from services.shared.versioning import config_hash

    assert main.AnalyzerConfig().recent_window == "15s"
    assert config_hash(main.AnalyzerConfig()) != config_hash(main.AnalyzerConfig(recent_window="30s"))
    assert main.RULES_VERSION == "rca-rules.2"


@pytest.mark.asyncio
async def test_collect_signals_asks_for_the_recent_window():
    queries = []
    analyzer = main.Analyzer()

    async def fake_query(expression):
        queries.append(expression)
        return []

    analyzer.query = fake_query
    try:
        signals = await analyzer.collect_signals()
    finally:
        await analyzer.close()
    assert signals["dependency_totals_recent"] == {} and signals["dependency_failures_recent"] == {}
    assert sum("[15s]" in q for q in queries) == 2 and len(queries) == 6
