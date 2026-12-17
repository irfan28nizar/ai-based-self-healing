"""Which strategies exist, which apply to which fault, and what each one is (design standard:
trigger, decision rule, execution method, verification step)."""
from __future__ import annotations

FAULT_CLASSES = ("crash", "error", "latency", "dependency", "cpu", "memory")  # owner's priority order
STRATEGIES = ("wait", "clear", "restart", "shed_load", "throttle", "fail_fast")

# "wait" (do nothing) is always a candidate. "clear" removes an injected failure through the
# service's own /admin/failure; it is listed only where the plan lists it. A crashed container can
# only be restarted.
CANDIDATES: dict[str, tuple[str, ...]] = {
    "crash": ("wait", "restart"),
    "error": ("wait", "clear", "restart"),
    "latency": ("wait", "clear", "restart", "shed_load"),
    "dependency": ("wait", "clear", "restart", "fail_fast"),
    "cpu": ("wait", "restart", "throttle"),
    "memory": ("wait", "restart"),
}

STRATEGY_DOCS: dict[str, dict[str, str]] = {
    "wait": {
        "trigger": "Any diagnosed fault; always a candidate so the system may prefer to do nothing.",
        "decision_rule": "Wins only if the fault is expected to end by itself sooner than any action would help.",
        "execution": "None. No call is made and no proposal is created.",
        "verification": "The incident ends on its own (detectors resolve).",
    },
    "clear": {
        "trigger": "Error burst, latency or dependency failure caused by a failure state inside a running service.",
        "decision_rule": "Lowest score among candidates; cheapest when the service process is healthy.",
        "execution": "POST /admin/failure {\"enabled\": false} on the faulty service (controller action clear_<svc>_failure).",
        "verification": "The service's own 5xx ratio is 0 over 30 s while its target is up.",
    },
    "restart": {
        "trigger": "Crash (the only fix), or any fault that clearing cannot or does not remove (CPU, memory).",
        "decision_rule": "Lowest score; costs a few seconds of downtime but always restores a fresh process.",
        "execution": "Recovery agent restarts the named container (restart_<svc>_service); never a shell, never another verb.",
        "verification": "up{job=<svc>} is 1 again (and the 5xx ratio stays 0).",
    },
    "shed_load": {
        "trigger": "Latency fault where the slow service must be protected while a fix is found.",
        "decision_rule": "Chosen only if it scores lower than clearing or restarting; it refuses real users, so it does not restore health.",
        "execution": "POST /admin/mitigation {\"kind\": \"shed_load\", \"shed_fraction\": 0.5} on the service (auto-expires).",
        "verification": "The service's p95 latency drops under 1 s.",
    },
    "throttle": {
        "trigger": "CPU saturation where the service should stay up with less work.",
        "decision_rule": "Chosen only if it scores lower than a restart; it caps the work but does not end the cause.",
        "execution": "POST /admin/mitigation {\"kind\": \"throttle\"} on the service (auto-expires).",
        "verification": "The service's CPU use falls under 0.4 cores over 30 s.",
    },
    "fail_fast": {
        "trigger": "Dependency failure seen from order-service.",
        "decision_rule": "Chosen only if it scores lower than fixing the dependency; orders keep failing, but quickly.",
        "execution": "POST /admin/mitigation {\"kind\": \"fail_fast\"} on order-service (auto-expires).",
        "verification": "order-service p95 latency stays under 1 s.",
    },
}
