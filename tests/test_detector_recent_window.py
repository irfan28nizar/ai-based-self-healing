"""F10/F11: rules need the signal in a short recent window as well as the 2 m window."""
from services.anomaly_detector import main as det


def signals(**overrides):
    base = {
        "up": {"user-service": 1, "order-service": 1, "payment-service": 1},
        "errors": {"order-service": 80}, "totals": {"order-service": 240},
        "latencies": {"payment-service": 3.0},
        "dependencies": {"order-service": 40},
        "errors_recent": {"order-service": 4},
        "latencies_recent": {"payment-service": 3.0},
        "dependencies_recent": {"order-service": 4},
    }
    base.update(overrides)
    return base


def triggered(checks):
    return {f"{s}:{r}" for s, rules in checks.items() for r, (hit, _) in rules.items() if hit}


def test_f10_ongoing_failure_triggers_all_gated_rules():
    hits = triggered(det.compute_checks(signals(), det.DetectorConfig()))
    assert hits == {"order-service:elevated_error_rate", "payment-service:elevated_latency", "order-service:dependency_failures"}


def test_f10_signal_only_in_the_long_window_does_not_trigger():
    quiet = signals(errors_recent={}, latencies_recent={}, dependencies_recent={})
    assert triggered(det.compute_checks(quiet, det.DetectorConfig())) == set()


def test_f11_each_rule_resolves_independently_when_its_own_signal_stops():
    only_deps_quiet = signals(dependencies_recent={})
    hits = triggered(det.compute_checks(only_deps_quiet, det.DetectorConfig()))
    assert "order-service:dependency_failures" not in hits
    assert "order-service:elevated_error_rate" in hits


def test_missing_recent_signals_do_not_gate_for_callers_that_omit_them():
    legacy = {k: v for k, v in signals().items() if not k.endswith("_recent")}
    assert len(triggered(det.compute_checks(legacy, det.DetectorConfig()))) == 3


def test_target_unavailable_is_not_gated():
    down = signals(up={"user-service": 1, "order-service": 1, "payment-service": 0})
    assert "payment-service:target_unavailable" in triggered(det.compute_checks(down, det.DetectorConfig()))


def test_explanations_report_the_recent_value():
    checks = det.compute_checks(signals(), det.DetectorConfig(recent_window="15s"))
    assert "last 15s" in checks["order-service"]["dependency_failures"][1]
