"""Slice 7.7: the Grafana dashboard and Prometheus config match the metrics the code exports."""
import json
import re
from pathlib import Path

from prometheus_client import Counter, Gauge

from services.anomaly_detector import main as detector
from services.incident_recorder import main as recorder
from services.ml_detector import main as ml_detector
from services.recovery_controller import main as controller
from services.root_cause_analyzer import main as analyzer

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD = json.loads((ROOT / "monitoring/grafana/dashboards/self-healing-overview.json").read_text())


def all_panels():
    """Every panel, including those inside collapsed rows (the dashboard groups detail in rows)."""
    flat = []
    for panel in DASHBOARD["panels"]:
        flat.append(panel)
        flat.extend(panel.get("panels", []))
    return flat


PROMETHEUS = (ROOT / "monitoring/prometheus.yml").read_text()


def exported_metrics():
    """metric name -> label names, for every Counter/Gauge the decision and recorder services define."""
    found = {}
    for module in (detector, analyzer, controller, recorder, ml_detector):
        for value in vars(module).values():
            if isinstance(value, (Counter, Gauge)):
                name = value._name + ("_total" if isinstance(value, Counter) else "")
                found[name] = tuple(value._labelnames)
    return found


def queries():
    return [(p["id"], p["title"], t["expr"]) for p in all_panels() for t in p.get("targets", [])]


def test_panel_ids_are_unique_and_layout_does_not_overlap():
    ids = [p["id"] for p in all_panels()]
    assert len(ids) == len(set(ids))
    boxes = [(p["gridPos"]["x"], p["gridPos"]["y"], p["gridPos"]["w"], p["gridPos"]["h"], p["id"]) for p in all_panels()]
    for i, (x, y, w, h, a) in enumerate(boxes):
        assert x + w <= 24
        for X, Y, W, H, b in boxes[i + 1:]:
            assert not (x < X + W and X < x + w and y < Y + H and Y < y + h), f"panels {a} and {b} overlap"


def test_every_rc_and_rec_metric_in_a_query_is_exported_with_those_labels():
    metrics = exported_metrics()
    seen = set()
    for pid, title, expr in queries():
        for name in re.findall(r"\b(rc_[a-z_]+|rec_[a-z_]+|ml_[a-z_]+)\b", expr):
            assert name in metrics, f"panel {pid} ({title}) queries unknown metric {name}"
            seen.add(name)
        for group in re.findall(r"by \(([^)]*)\)", expr):
            names = set(re.findall(r"rc_[a-z_]+|rec_[a-z_]+|ml_[a-z_]+", expr))
            labels = {label.strip() for label in group.split(",")}
            if names:
                assert any(labels <= set(metrics[n]) for n in names), f"panel {pid}: {labels} not labels of {names}"
    assert {"rc_controller_healthy", "rc_dry_run_active", "rc_kill_switch_active", "rc_action_held",
            "rc_proposals_created_total", "rc_proposals_denied_total", "rc_actions_total",
            "rec_recorder_healthy", "rec_incident_open", "rec_source_up", "rec_incidents_closed_total",
            "ml_anomaly_score", "ml_anomaly_threshold", "ml_anomaly_active"} <= seen


def test_every_service_that_exports_metrics_is_scraped():
    for job in ("user-service", "order-service", "payment-service", "anomaly-detector", "root-cause-analyzer",
                "recovery-controller", "incident-recorder", "ml-detector"):
        assert f"job_name: {job}" in PROMETHEUS and f"targets: [{job}:8000]" in PROMETHEUS


def test_state_panels_use_readable_mappings():
    by_id = {p["id"]: p for p in all_panels()}
    mapping = by_id[12]["fieldConfig"]["defaults"]["mappings"][0]["options"]
    assert mapping["1"]["text"] == "DRY RUN" and "LIVE" in mapping["0"]["text"]
    assert "ENGAGED" in by_id[13]["fieldConfig"]["defaults"]["mappings"][0]["options"]["1"]["text"]
    assert by_id[19]["fieldConfig"]["defaults"]["mappings"][0]["options"]["1"]["text"] == "OPEN"


def test_held_actions_gauge_has_one_series_per_registered_action_from_start():
    from prometheus_client import generate_latest

    text = generate_latest().decode()
    for action in controller.ACTION_REGISTRY:
        assert f'rc_action_held{{action_id="{action}"}}' in text
