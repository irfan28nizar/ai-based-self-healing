"""Phase 8 slice 8.4: every strategy in the catalogue maps to a controller action."""
from services.recovery_controller import main as rc
from strategy import STRATEGIES

# strategy -> action ids per target service (wait has none by design)
def action_ids(strategy, service):
    name = service.replace("-service", "")
    return {
        "clear": f"clear_{name}_failure",
        "restart": f"restart_{name}_service",
        "shed_load": f"shed_load_{name}_service",
        "throttle": f"throttle_{name}_service",
        "fail_fast": "fail_fast_order_service",
    }[strategy]


def test_every_executable_strategy_has_a_registry_action_for_every_service():
    for strategy in STRATEGIES:
        if strategy == "wait":
            continue
        for service in ("user-service", "order-service", "payment-service"):
            if strategy == "fail_fast" and service != "order-service":
                continue
            entry = rc.ACTION_REGISTRY[action_ids(strategy, service)]
            assert entry["target_service"] == service and entry["postcondition_query"] and entry["liveness_query"]


def test_mitigation_entries_are_bounded_and_call_only_the_mitigation_endpoint():
    mitigations = {k: v for k, v in rc.ACTION_REGISTRY.items() if v.get("kind") == "mitigation"}
    assert len(mitigations) == 7
    for entry in mitigations.values():
        assert entry["endpoint"] == "/admin/mitigation"
        assert entry["payload"]["kind"] in ("throttle", "shed_load", "fail_fast")
        assert entry["payload"]["max_duration_seconds"] == rc.MITIGATION_SECONDS <= 600
        assert entry["postcondition_target"] == 1.0 and "bool" in entry["postcondition_query"]


def test_the_registry_holds_no_other_endpoints():
    endpoints = {v["endpoint"] for v in rc.ACTION_REGISTRY.values()}
    assert endpoints == {None, "/admin/failure", "/admin/mitigation"}
