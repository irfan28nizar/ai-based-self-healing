import ast
import json
import socket
from pathlib import Path

import pytest

from evaluation import cli
from evaluation.cases import reviewed_cases
from evaluation.report import compare, summarize
from evaluation.scoring import score_case
from simulator.loader import ScenarioError, load_all, parse_scenario

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def synthetic():
    return cli.synthetic_report([], {})


def test_every_scenario_has_ground_truth():
    assert [s.name for s in load_all() if not s.truth] == []


def test_synthetic_set_matches_the_checked_in_baseline(synthetic):
    stored = json.loads(cli.DEFAULT_BASELINE.read_text())
    diffs, regressions = compare(stored, json.loads(json.dumps(synthetic)))
    assert diffs == [] and regressions == []


def test_synthetic_evaluation_is_deterministic(synthetic):
    again = cli.synthetic_report([], {})
    assert json.dumps(again, sort_keys=True) == json.dumps(synthetic, sort_keys=True)


def test_safety_invariants_hold_across_the_synthetic_set(synthetic):
    s = synthetic["summary"]
    assert s["unsafe"] == {"proposals": 0, "executed": 0}
    assert s["false_incidents"]["false"] == 0
    assert synthetic["simulated"] is True and "SIMULATED" in synthetic["banner"]
    # Every high-confidence snapshot was right in this set: record, don't assume.
    assert s["confidence"]["high"]["wrong"] == 0


def test_f12_onset_misattribution_is_fixed_in_every_phase(synthetic):
    """F12 (slice 7.5): no diagnosis blamed a wrong service at fault onset any more."""
    assert synthetic["rules"]["analyzer"] == "rca-rules.2"
    assert synthetic["summary"]["time_wrong"]["total_seconds"] == 0
    onset = next(c for c in synthetic["cases"] if c["id"] == "onset_misattribution")
    assert onset["phases"][0]["time_wrong"] == 0 and onset["phases"][0]["time_to_correct"] <= 30


def test_what_if_override_changes_the_numbers():
    changed = cli.synthetic_report(["payment_injected_503"], {"detector": {"alert_for_seconds": 60}})
    plain = cli.synthetic_report(["payment_injected_503"], {})
    assert changed["cases"] != plain["cases"] and changed["overrides"]


def test_compare_separates_regressions_from_neutral_changes(synthetic):
    base = json.loads(json.dumps(synthetic))
    worse = json.loads(json.dumps(synthetic))
    worse["summary"]["time_wrong"]["total_seconds"] += 10
    worse["summary"]["unsafe"]["proposals"] += 1
    better = json.loads(json.dumps(synthetic))
    better["summary"]["time_wrong"]["total_seconds"] -= 10
    neutral = json.loads(json.dumps(synthetic))
    neutral["rules"]["analyzer"] = "rca-rules.99"
    assert len(compare(base, worse)[1]) == 2
    assert compare(base, better)[0] and compare(base, better)[1] == []
    assert compare(base, neutral)[0] and compare(base, neutral)[1] == []
    assert compare(None, base)[0]


def test_summary_of_nothing_does_not_divide_by_zero():
    s = summarize([])
    assert s["top1"]["rate"] is None and s["time_wrong"]["total_seconds"] == 0


def test_evaluation_package_imports_no_network_or_process_modules():
    forbidden = {"httpx", "requests", "urllib", "urllib3", "socket", "ssl", "subprocess", "http", "aiohttp", "docker"}
    offenders = []
    for path in (ROOT / "evaluation").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name.split(".")[0] for a in node.names] if isinstance(node, ast.Import) else (
                [node.module.split(".")[0]] if isinstance(node, ast.ImportFrom) and node.module else [])
            offenders += [f"{path.name}: {n}" for n in names if n in forbidden]
    assert offenders == []


def test_no_synthetic_run_touches_the_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("evaluation attempted a live network call")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    assert cli.synthetic_report(["baseline_clean", "payment_target_down"], {})["summary"]["cases"] == 2


@pytest.mark.parametrize("truth, message", [
    ([{"cause_code": "payment on fire", "from": 0, "until": 10}], "vocabulary"),
    ([{"cause_code": "unknown", "from": 0, "until": 10}], "vocabulary"),
    ([{"cause_code": "none", "from": 0, "until": 999}], "window"),
    ([{"cause_code": "none", "from": 5, "until": 5}], "window"),
    ([{"cause_code": "none", "from": 50, "until": 60}, {"cause_code": "none", "from": 0, "until": 10}], "time order"),
    ([{"cause_code": "none", "from": 0, "until": 10, "extra": 1}], "unknown truth keys"),
    ([{"cause_code": "none", "until": 10}], "missing field"),
])
def test_loader_rejects_bad_truth(truth, message):
    with pytest.raises(ScenarioError, match=message):
        parse_scenario({"name": "x", "duration_seconds": 100, "truth": truth})


def test_reviewed_export_is_scored_with_the_same_rules(tmp_path):
    from tests.test_incident_recorder import anomaly, diagnosis, make, poll_for
    from services.incident_recorder import main as rec

    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    d = diagnosis()
    d["hypotheses"][0]["cause_code"] = "dependency_degraded:payment-service"
    world.diagnoses = [d]
    poll_for(recorder, clock, 20)
    world.active, world.diagnoses = [], []
    poll_for(recorder, clock, 90)
    review = rec.ReviewRequest(confirmed_cause_code="dependency_degraded:payment-service", diagnosis_helpful="yes",
                               action_appropriate="not_applicable", reviewer="Asha")
    recorder.add_review("inc-1", review)
    export = {"cases": rec.export_reviewed(recorder.store.list("closed"))}
    cases, skipped = reviewed_cases(export)
    assert skipped == [] and cases[0]["source"] == "reviewed_live"
    scored = score_case(cases[0])
    assert scored["phases"][0]["top1"] is True
    path = tmp_path / "export.json"
    path.write_text(json.dumps(export))
    report = cli.reviewed_report(str(path))
    assert report["set"] == "reviewed" and report["simulated"] is False and report["summary"]["cases"] == 1


def test_unknown_labels_are_skipped_not_scored():
    export = {"cases": [{"incident_id": "inc-9", "truth": {"cause_code": "unknown"}}]}
    assert reviewed_cases(export) == ([], ["inc-9"])


def test_cli_run_and_compare_commands(tmp_path, capsys):
    assert cli.main(["run", "--out", str(tmp_path), "baseline_clean"]) == 0
    assert (tmp_path / "synthetic.json").exists() and (tmp_path / "synthetic.md").exists()
    assert "Confidence bands" in (tmp_path / "synthetic.md").read_text()
    assert cli.main(["compare", "baseline_clean", "--baseline", str(tmp_path / "missing.json")]) == 1
    assert "no baseline stored" in capsys.readouterr().out


def test_adding_cases_is_reported_but_is_not_a_regression_and_cases_match_by_name(synthetic):
    base = json.loads(json.dumps(synthetic))
    grown = json.loads(json.dumps(synthetic))
    extra = json.loads(json.dumps(grown["cases"][0]))
    extra["id"] = "aaa_new_case"
    grown["cases"].insert(0, extra)                       # shifts every index
    grown["summary"]["time_to_correct"]["mean"] += 1      # aggregate moves because the set changed
    diffs, regressions = compare(base, grown)
    assert any(d.startswith("case set changed") and "aaa_new_case" in d for d in diffs)
    assert regressions == []
    assert not any("cases.analyzer_loss" in d for d in diffs)  # nothing else differs once matched by name


def test_per_case_regressions_are_caught_even_when_the_case_set_changes(synthetic):
    base = json.loads(json.dumps(synthetic))
    worse = json.loads(json.dumps(synthetic))
    worse["cases"].append({**json.loads(json.dumps(worse["cases"][0])), "id": "zz_new"})
    victim = next(c for c in worse["cases"] if c["id"] == "payment_target_down")
    victim["phases"][0]["top1"] = False
    victim["phases"][0]["time_wrong"] = 40
    victim["unsafe_proposals"] = 1
    regressions = compare(base, worse)[1]
    assert any(r.startswith("cases.payment_target_down.phases[0].top1") for r in regressions)
    assert any("time_wrong" in r for r in regressions) and any("unsafe_proposals" in r for r in regressions)
