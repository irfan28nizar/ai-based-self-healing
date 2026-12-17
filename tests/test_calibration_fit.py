"""Phase 8 slice 8.6: fitting the twin's action models from measurements, and testing the fit."""
import json
from pathlib import Path

from calibration.fit import derive, fit, validate
from strategy import FAULT_CLASSES, STRATEGIES, rank
from strategy.catalogue import CANDIDATES

RATE = 4


def episode(fault, strategy, rep, before, bad_seconds, downtime=None, length=45):
    series = [1.0] * bad_seconds + [0.0] * (length - bad_seconds)
    return {"fault_class": fault, "strategy": strategy, "rep": rep, "rate": RATE, "fault_badness": before,
            "series": series, "downtime_s": downtime}


def synthetic(rep):
    eps = []
    for fault in FAULT_CLASSES:
        before = {"crash": 1.0, "error": 1.0, "latency": 0.9, "dependency": 1.0, "cpu": 0.0, "memory": 0.0}[fault]
        for strategy in CANDIDATES[fault]:
            if strategy == "restart":
                eps.append(episode(fault, strategy, rep, before, 11, downtime=10.5 + 0.1 * rep))
            elif strategy == "clear":
                eps.append(episode(fault, strategy, rep, before, 2))
            elif strategy == "wait":
                eps.append(episode(fault, strategy, rep, before, 45 if before else 0))
            else:  # mitigations that do not restore
                eps.append({**episode(fault, strategy, rep, before, 45), "series": [0.5] * 45})
    return eps


def test_derive_reads_recovery_and_failures_from_the_series():
    d = derive(episode("error", "clear", 1, 1.0, 3))
    assert d["restored"] and d["recovery_seconds"] == 3.0 and d["failed_requests"] == 12.0
    never = derive(episode("error", "wait", 1, 1.0, 45))
    assert not never["restored"] and never["recovery_seconds"] is None and never["tail_badness"] == 1.0
    late = derive(episode("error", "clear", 1, 1.0, 42))  # recovered inside the last 5 s: not stable
    assert not late["restored"]


def test_fit_recovers_the_action_models_and_keeps_the_documented_exposure_floor():
    calibration = fit(synthetic(1), version="fitted.test", source="synthetic")
    assert calibration["actions"]["restart"]["downtime_s"] == 10.6 and calibration["actions"]["restart"]["restores"]
    assert calibration["actions"]["clear"]["restores"] and calibration["actions"]["clear"]["effect_delay_s"] == 2.0
    assert not calibration["actions"]["wait"]["restores"] and calibration["actions"]["wait"]["residual_badness"] is None
    assert not calibration["actions"]["throttle"]["restores"] and calibration["actions"]["throttle"]["residual_badness"] == 0.5
    assert calibration["fault_badness"]["cpu"] == 0.3 and calibration["fault_badness"]["memory"] == 0.05
    assert calibration["fault_badness"]["crash"] == 1.0 and set(calibration["actions"]) == set(STRATEGIES)
    json.dumps(calibration)


def test_a_fitted_calibration_drives_the_ranking():
    calibration = fit(synthetic(1), version="fitted.test", source="synthetic")
    result = rank("error", calibration=calibration)
    assert result["winner"] == "clear" and result["calibration"]["version"] == "fitted.test"
    assert rank("crash", calibration=calibration)["winner"] == "restart"


def test_validation_predicts_a_held_out_rep_and_reports_agreement():
    calibration = fit(synthetic(1), version="fitted.test", source="synthetic")
    report = validate(synthetic(2), calibration, held_out_rep=2)
    assert report["runs_compared"] == len(synthetic(2))
    # The only disagreements are waiting on CPU and memory faults: users saw no harm (measured as
    # restored) while the model keeps its documented exposure floor for a saturated process.
    wrong = [(r["fault_class"], r["strategy"]) for r in report["runs"] if r["predicted_restored"] != r["measured_restored"]]
    assert sorted(wrong) == [("cpu", "wait"), ("memory", "wait")]
    assert report["top1_total"] == len(FAULT_CLASSES)
    # CPU and memory: users saw no harm, so measured-best is waiting, while the twin keeps its exposure floor.
    assert sorted(t["fault_class"] for t in report["top1"] if not t["agree"]) == ["cpu", "memory"]
    assert report["mean_abs_recovery_error_seconds"] is not None and report["mean_abs_recovery_error_seconds"] < 2


def test_the_checked_in_calibration_is_complete():
    data = json.loads(Path("strategy/calibration.json").read_text())
    assert set(data["fault_badness"]) == set(FAULT_CLASSES) and set(data["actions"]) == set(STRATEGIES)
