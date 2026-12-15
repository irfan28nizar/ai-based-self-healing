"""Slice 6.4: reports, baseline comparison, sweeps, determinism and isolation."""
import ast
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from simulator import BANNER
from simulator.cli import DEFAULT_BASELINE, apply_sets, main, parse_sets, run_all
from simulator.loader import load_all
from simulator.report import build_report, build_summary, compare, dumps, to_markdown
from simulator.runner import run_and_check

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = {s.name: s for s in load_all()}


def report_for(name, sets=None):
    scenario = apply_sets(SCENARIOS[name], sets or {})
    return build_report(run_and_check(scenario), scenario)


# ------------------------------------------------------------ metrics/reports
def test_metrics_for_target_down_incident():
    m = report_for("payment_target_down")["metrics"]
    assert m["assessment"] == "detected"
    assert m["detection_delay_seconds"] == 20  # fault 60, anomaly 80
    assert m["diagnosis_delay_seconds"] == 23
    assert m["time_to_proposal_seconds"] == 37
    assert m["proposals_created"] == 1
    assert m["false_actions"] == 0


def test_undetectable_and_healthy_assessments_never_conflated():
    assert report_for("no_traffic_with_fault")["metrics"]["assessment"] == "undetectable"
    assert report_for("no_traffic_with_fault")["metrics"]["missed_detections"] == 1
    assert report_for("baseline_clean")["metrics"]["assessment"] == "healthy"


def test_false_actions_counts_actions_in_must_not_act_scenarios():
    scenario = SCENARIOS["payment_injected_503"]
    result = run_and_check(scenario)
    result["events"].append({"t": 1, "type": "action_call", "target": "payment-service", "ok": True})
    from simulator.report import compute_metrics

    assert compute_metrics(result, scenario)["false_actions"] == 1


def test_every_report_is_labelled_simulated():
    for name in ("baseline_clean", "payment_target_down", "transient_blip"):
        report = report_for(name)
        assert report["simulated"] is True and report["banner"] == BANNER
        assert json.loads(dumps(report))["simulated"] is True
        assert build_summary(report)["simulated"] is True
        assert to_markdown(report).startswith(f"> **{BANNER}**")


# ----------------------------------------------------------------- baseline
def test_checked_in_baseline_matches_current_behaviour():
    assert sorted(p.stem for p in DEFAULT_BASELINE.glob("*.json")) == sorted(SCENARIOS)
    diffs = []
    for report in run_all([], {}):
        stored = json.loads((DEFAULT_BASELINE / f"{report['scenario']}.json").read_text())
        diffs += compare(stored, build_summary(report))
    assert diffs == [], "behaviour changed; review and re-run `python -m simulator baseline`:\n" + "\n".join(diffs)


def test_threshold_sweep_produces_readable_diff():
    stored = json.loads((DEFAULT_BASELINE / "payment_injected_503.json").read_text())
    sets = parse_sets(["detector.alert_for_seconds=0"])
    diffs = compare(stored, build_summary(report_for("payment_injected_503", sets)))
    assert "payment_injected_503: metric detection_delay_seconds: 20 -> 0" in diffs
    assert any("timeline" in d for d in diffs)


def test_compare_reports_missing_baseline_and_outcome_change():
    summary = build_summary(report_for("baseline_clean"))
    assert compare(None, summary) == ["baseline_clean: no baseline recorded"]
    changed = {**summary, "outcome": "fail"}
    assert any("outcome" in d for d in compare(summary, changed))


def test_parse_sets_types_and_validation():
    assert parse_sets(["detector.alert_for_seconds=10", "controller.dry_run=false", 'controller.allowed_confidence=["high","medium"]']) == {
        "detector": {"alert_for_seconds": 10},
        "controller": {"dry_run": False, "allowed_confidence": ["high", "medium"]},
    }
    with pytest.raises(SystemExit):
        parse_sets(["nonsense"])
    with pytest.raises(SystemExit):
        parse_sets(["world.x=1"])


# -------------------------------------------------------------- determinism
def test_two_runs_are_identical_in_process():
    assert dumps(report_for("payment_target_down")) == dumps(report_for("payment_target_down"))


def test_output_is_identical_across_processes_and_hash_seeds(tmp_path):
    outputs = []
    for seed in ("1", "12345"):
        out = tmp_path / seed
        env = {**os.environ, "PYTHONHASHSEED": seed}
        subprocess.run(
            [sys.executable, "-m", "simulator", "run", "payment_target_down", "simultaneous_failures", "--out", str(out)],
            cwd=ROOT, env=env, check=True, capture_output=True,
        )
        outputs.append({p.name: p.read_bytes() for p in sorted(out.iterdir())})
    assert outputs[0] == outputs[1]
    assert set(outputs[0]) == {"payment_target_down.json", "payment_target_down.md", "simultaneous_failures.json", "simultaneous_failures.md"}


def test_cli_run_and_compare_exit_codes(tmp_path, capsys):
    assert main(["run", "baseline_clean", "--out", str(tmp_path)]) == 0
    assert (tmp_path / "baseline_clean.json").exists()
    assert main(["compare", "baseline_clean"]) == 0
    assert main(["compare", "payment_injected_503", "--set", "detector.alert_for_seconds=0"]) == 1
    assert "detection_delay_seconds" in capsys.readouterr().out


# ---------------------------------------------------------------- isolation
FORBIDDEN_IMPORTS = {"httpx", "requests", "urllib", "urllib3", "socket", "ssl", "subprocess", "http", "aiohttp", "docker", "websockets", "ftplib", "smtplib"}


def test_simulator_package_imports_no_network_or_process_modules():
    offenders = []
    for path in (ROOT / "simulator").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            offenders += [f"{path.name}: {n}" for n in names if n in FORBIDDEN_IMPORTS]
    assert offenders == []


def test_simulator_is_not_shipped_in_the_service_image():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY services" in dockerfile and "simulator" not in dockerfile
    assert "simulator" in (ROOT / ".dockerignore").read_text().split()


def test_no_scenario_can_touch_the_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("simulator attempted a live network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "request", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "get", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "post", refuse)
    reports = run_all([], {})
    assert len(reports) == len(SCENARIOS)
    assert all(r["simulated"] for r in reports)


def test_action_adapter_refuses_anything_but_the_allowlisted_call():
    import asyncio

    from simulator.harness import Harness, SimulationError

    harness = Harness(SCENARIOS["baseline_clean"])
    try:
        with pytest.raises(SimulationError):
            asyncio.run(harness.controller.call_action("payment-service", "/anything-else", {"enabled": False}))
        with pytest.raises(SimulationError):
            asyncio.run(harness.controller.call_action("payment-service", "/admin/failure", {"enabled": True}))
    finally:
        asyncio.run(harness.controller.close())
        asyncio.run(harness.detector.close())
        asyncio.run(harness.analyzer.close())
