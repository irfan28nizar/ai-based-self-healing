import json
import re
from dataclasses import replace
from pathlib import Path

import pytest

from services.anomaly_detector import main as det
from services.recovery_controller import main as rc
from services.root_cause_analyzer import main as rca
from services.shared.versioning import config_hash, stamp

GOLDEN = Path(__file__).parent / "golden"
VOCABULARY = re.compile(
    r"^(dependency_unavailable:(user|payment)-service"
    r"|dependency_degraded:(user|payment)-service"
    r"|target_unavailable:(user|order|payment)-service"
    r"|local_behavior:order-service"
    r"|multiple_targets_unavailable"
    r"|insufficient_evidence)$"
)
DISPLAY_FOR = {
    "dependency_unavailable": "{svc} is unavailable",
    "target_unavailable": "{svc} is unavailable",
    "dependency_degraded": "{svc} is failing or degraded",
}


def hypotheses_in(node):
    if isinstance(node, dict):
        if "cause" in node and "confidence" in node:
            yield node
        for value in node.values():
            yield from hypotheses_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from hypotheses_in(item)


def test_config_hash_is_stable_and_changes_with_any_threshold():
    base = det.DetectorConfig()
    assert config_hash(base) == config_hash(det.DetectorConfig())
    assert len(config_hash(base)) == 8
    assert config_hash(replace(base, alert_for_seconds=base.alert_for_seconds + 1)) != config_hash(base)


def test_stamp_carries_version_and_hash():
    assert stamp("x-rules.1", det.DetectorConfig()) == {
        "rules_version": "x-rules.1",
        "config_hash": config_hash(det.DetectorConfig()),
    }


def test_every_golden_hypothesis_has_a_cause_code_from_the_vocabulary_matching_its_text():
    seen = 0
    for path in GOLDEN.glob("analyzer_*.json"):
        for hyp in hypotheses_in(json.loads(path.read_text())):
            code = hyp["cause_code"]
            assert VOCABULARY.match(code), (path.name, code)
            kind, _, svc = code.partition(":")
            if kind in DISPLAY_FOR:
                assert hyp["cause"] == DISPLAY_FOR[kind].format(svc=svc)
            seen += 1
    assert seen >= 8


def test_display_cause_text_still_drives_the_controllers_action_mapping():
    controller = rc.Controller(config=rc.ControllerConfig.from_globals())
    assert controller._cause_to_action("payment-service is unavailable") == "clear_payment_failure"
    assert controller._cause_to_action("user-service is failing or degraded") == "clear_user_failure"
    assert controller._cause_to_action("insufficient evidence") is None


def test_every_decision_output_is_stamped_with_its_component_version():
    assert det.RULES_VERSION == "detector-rules.1"
    assert rca.RULES_VERSION == "rca-rules.3"
    assert rc.RULES_VERSION == "controller-rules.4"
    for name in ("controller_lifecycle_succeeded",):
        text = (GOLDEN / f"{name}.json").read_text()
        assert '"rules_version": "controller-rules.4"' in text and '"config_hash"' in text
    text = (GOLDEN / "analyzer_payment_down_high.json").read_text()
    assert f'"rules_version": "{rca.RULES_VERSION}"' in text
    assert '"rules_version": "detector-rules.1"' in (GOLDEN / "detector_latency_and_deps.json").read_text()


def test_health_endpoints_expose_the_version_and_hash():
    from fastapi.testclient import TestClient

    for module in (det, rca, rc):
        body = TestClient(module.app).get("/health").json()
        assert body["rules_version"] == module.RULES_VERSION
        assert re.fullmatch(r"[0-9a-f]{8}", body["config_hash"])
