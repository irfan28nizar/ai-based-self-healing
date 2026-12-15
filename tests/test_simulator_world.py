"""Slice 6.1: world model, metric store and windowed maths (hand-computed)."""
import pytest

from simulator.metrics import MetricStore, parse_window, weighted_quantile
from simulator.topology import TopologyError, load_topology, parse_topology
from simulator.world import World


def run(world, seconds):
    for t in range(seconds + 1):
        world.tick(t)


def counter(world, metric, **labels):
    return world.store.counters.get(MetricStore._key(metric, labels), 0.0)


def make(rps=2.0):
    return World(load_topology(), traffic=[(0, rps)])


def test_topology_loads_and_orders_calls():
    topology = load_topology()
    assert topology.version == "self_healing_demo.v1"
    assert [e.callee for e in topology.edges_from("order")] == ["user", "payment"]
    assert topology.name_of("payment") == "payment-service"


def test_topology_rejects_bad_edges():
    base = {
        "version": "v", "scrape_interval_seconds": 5, "client_timeout_seconds": 5,
        "services": {"a": {"name": "a", "baseline_latency_seconds": 0.1}},
    }
    with pytest.raises(TopologyError):
        parse_topology({**base, "edges": [{"caller": "a", "callee": "zzz", "operation": "x", "position": 1}]})
    with pytest.raises(TopologyError):
        parse_topology({**base, "edges": [
            {"caller": "a", "callee": "a", "operation": "x", "position": 1},
            {"caller": "a", "callee": "a", "operation": "y", "position": 1}]})
    with pytest.raises(TopologyError):
        parse_topology({"version": "v"})


def test_healthy_traffic_counts():
    world = make(2.0)
    run(world, 10)  # ticks 0..10 -> rate 2 each tick -> 22 orders
    assert world.requests_offered == 22
    assert counter(world, "http_requests_total", service="order-service", status_code="201") == 22
    assert counter(world, "http_requests_total", service="user-service", status_code="200") == 22
    assert counter(world, "http_requests_total", service="payment-service", status_code="201") == 22
    assert counter(world, "dependency_requests_total", caller="order-service", dependency="payment-service", operation="create_payment", outcome="success") == 22
    assert counter(world, "business_events_total", service="order-service", event="order_creation", outcome="confirmed") == 22
    assert counter(world, "business_events_total", service="payment-service", event="payment_authorization", outcome="authorized") == 22


def test_fractional_rate_is_deterministic():
    world = make(0.5)
    run(world, 9)  # 10 ticks at 0.5 -> exactly 5 requests
    assert world.requests_offered == 5


def test_payment_injected_503_keeps_target_up_and_counts_5xx():
    world = make(2.0)
    world.apply_fault("payment", "unavailable")
    run(world, 4)  # 5 ticks -> 10 orders
    assert world.up_by_job()["payment-service"] == 1.0  # F3/F4 fidelity
    assert counter(world, "http_requests_total", service="payment-service", status_code="503") == 10
    assert counter(world, "http_requests_total", service="order-service", status_code="502") == 10
    assert counter(world, "dependency_requests_total", caller="order-service", dependency="payment-service", operation="create_payment", outcome="http_error") == 10
    assert counter(world, "business_events_total", service="order-service", event="order_creation", outcome="dependency_error") == 10
    # user still called and healthy
    assert counter(world, "dependency_requests_total", caller="order-service", dependency="user-service", operation="get_user", outcome="success") == 10


def test_user_failure_means_payment_is_never_called():
    world = make(2.0)
    world.apply_fault("user", "error")
    world.apply_fault("payment", "unavailable")
    run(world, 4)
    assert counter(world, "http_requests_total", service="user-service", status_code="500") == 10
    assert counter(world, "dependency_requests_total", caller="order-service", dependency="payment-service", operation="create_payment", outcome="http_error") == 0
    assert counter(world, "http_requests_total", service="payment-service", status_code="503") == 0


def test_target_down_gives_connection_errors_and_up_zero():
    world = make(1.0)
    world.apply_fault("payment", "target_down")
    run(world, 5)  # 6 requests
    assert world.up_by_job()["payment-service"] == 0.0
    assert counter(world, "dependency_requests_total", caller="order-service", dependency="payment-service", operation="create_payment", outcome="connection_error") == 6
    assert counter(world, "business_events_total", service="order-service", event="order_creation", outcome="dependency_unavailable") == 6
    assert not any(k[0] == "http_requests_total" and ("service", "payment-service") in k[1] for k in world.store.counters)
    assert world.admin_clear_failure("payment") is False  # unreachable
    world.apply_fault("payment", "target_up")
    assert world.admin_clear_failure("payment") is True


def test_order_injected_failure_dries_up_dependency_traffic():
    world = make(2.0)
    world.apply_fault("order", "unavailable")
    run(world, 4)
    assert counter(world, "http_requests_total", service="order-service", status_code="503") == 10
    assert not any(k[0] == "dependency_requests_total" for k in world.store.counters)


def test_slow_dependency_latency_and_timeout():
    world = make(1.0)
    world.apply_fault("payment", "slow", 3.0)
    run(world, 10)
    assert world.store.p95_by("dependency_request_duration_seconds", "dependency", "2m")["payment-service"] == pytest.approx(3.01)
    assert world.store.p95_by("http_request_duration_seconds", "service", "2m")["order-service"] == pytest.approx(0.02 + 0.01 + 3.01)
    timeout_world = make(1.0)
    timeout_world.apply_fault("payment", "slow", 6.0)  # >= 5 s client timeout
    run(timeout_world, 5)
    assert counter(timeout_world, "dependency_requests_total", caller="order-service", dependency="payment-service", operation="create_payment", outcome="timeout") == 6
    assert counter(timeout_world, "business_events_total", service="order-service", event="order_creation", outcome="dependency_unavailable") == 6
    assert timeout_world.store.p95_by("dependency_request_duration_seconds", "dependency", "2m")["payment-service"] == 5.0


def test_clear_restores_normal_behaviour():
    world = make(1.0)
    world.apply_fault("payment", "unavailable")
    run(world, 2)
    world.apply_fault("payment", "clear")
    for t in range(3, 6):
        world.tick(t)
    assert counter(world, "http_requests_total", service="payment-service", status_code="503") == 3
    assert counter(world, "http_requests_total", service="payment-service", status_code="201") == 3


def test_increase_is_last_minus_first_sample_in_window():
    world = make(1.0)
    run(world, 130)
    # scrapes at t=0,5,...,130; value at t is t+1 requests (ticks 0..t at 1 rps).
    # Window 2m keeps samples with 10 < t <= 130 -> first t=15 (16), last t=130 (131).
    result = world.store.increase_by("http_requests_total", "service", "2m", {"status_code": "201"})
    assert result["order-service"] == 131 - 16
    short = world.store.increase_by("http_requests_total", "service", "30s", {"status_code": "201"})
    # 30s window keeps 100 < t <= 130 -> first t=105 (106), last t=130 (131).
    assert short["order-service"] == 131 - 106


def test_increase_needs_two_samples_and_supports_predicates():
    world = make(1.0)
    world.tick(0)
    assert world.store.increase_by("http_requests_total", "service", "2m") == {}
    world.apply_fault("payment", "unavailable")
    run(world, 12)
    errors = world.store.increase_by("http_requests_total", "service", "2m", {"status_code": lambda s: s.startswith("5")})
    assert "payment-service" in errors and errors["payment-service"] > 0


def test_weighted_quantile_hand_computed():
    assert weighted_quantile([(0.1, 90), (2.0, 10)], 0.95) == 2.0
    assert weighted_quantile([(0.1, 96), (2.0, 4)], 0.95) == 0.1
    assert weighted_quantile([(5.0, 1)], 0.95) == 5.0


def test_prometheus_down_stops_scrapes():
    world = make(1.0)
    run(world, 10)
    n = len(world.store.samples)
    world.apply_monitoring_fault("prometheus_down", True)
    for t in range(11, 20):
        world.tick(t)
    assert len(world.store.samples) == n


def test_parse_window():
    assert parse_window("2m") == 120 and parse_window("30s") == 30
    with pytest.raises(ValueError):
        parse_window("2x")


def test_bad_fault_inputs_rejected():
    world = make()
    with pytest.raises(ValueError):
        world.apply_fault("nope", "unavailable")
    with pytest.raises(ValueError):
        world.apply_fault("payment", "explode")
