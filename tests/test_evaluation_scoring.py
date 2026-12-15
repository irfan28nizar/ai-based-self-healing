import pytest

from evaluation import scoring as sc

PAY_DEG = "dependency_degraded:payment-service"
PAY_UNAV = "dependency_unavailable:payment-service"


def snap(t, service, code, confidence="medium", status="diagnosed", codes=None):
    return {"t": t, "service": service, "status": status, "cause_code": code, "confidence": confidence,
            "codes": codes if codes is not None else ([code] if code else [])}


def case(snapshots, phases=None, anomalies=(70,), proposals=(), duration=400):
    return {"source": "synthetic", "id": "c", "duration": duration,
            "phases": phases or [{"cause_code": PAY_DEG, "from": 60, "until": 300, "abstain_ok": False}],
            "anomalies": list(anomalies), "snapshots": snapshots, "proposals": list(proposals)}


@pytest.mark.parametrize("code, expected", [
    ("dependency_degraded:payment-service", "correct"),
    ("dependency_unavailable:payment-service", "neutral"),     # same service, other kind
    ("dependency_degraded:user-service", "wrong"),
    ("local_behavior:order-service", "wrong"),                 # blames order while payment fails
    ("insufficient_evidence", "neutral"),
    ("multiple_targets_unavailable", "neutral"),
    (None, "neutral"),
])
def test_classify_against_a_payment_degraded_truth(code, expected):
    assert sc.classify(code, PAY_DEG) == expected


def test_dependency_and_target_unavailable_are_one_class():
    assert sc.classify("target_unavailable:payment-service", PAY_UNAV) == "correct"
    assert sc.classify("dependency_unavailable:payment-service", "target_unavailable:payment-service") == "correct"


def test_abstention_truths_blame_no_service():
    assert sc.classify("insufficient_evidence", "insufficient_evidence") == "correct"
    assert sc.classify(PAY_DEG, "insufficient_evidence") == "wrong"
    assert sc.classify(PAY_DEG, "none") == "wrong"


def test_time_wrong_counts_seconds_a_wrong_service_leads_inside_the_window():
    c = case([snap(70, "order-service", "insufficient_evidence", "low", codes=["insufficient_evidence"]),
              snap(90, "order-service", "local_behavior:order-service", "low"),
              snap(110, "order-service", PAY_DEG)])
    p = sc.score_phase(c, 0)
    assert p["time_wrong"] == 20 and p["top1"] and p["time_to_correct"] == 40


def test_a_cleared_snapshot_ends_a_stream():
    c = case([snap(90, "order-service", "local_behavior:order-service", "low"),
              snap(100, "order-service", None, None, status="cleared")])
    assert sc.score_phase(c, 0)["time_wrong"] == 10
    assert sc.streams_at(c["snapshots"], 105) == {}


def test_tail_counts_blame_of_the_wrong_service_after_the_fault_clears():
    c = case([snap(70, "order-service", PAY_DEG), snap(320, "order-service", "local_behavior:order-service", "low")],
             duration=500)
    p = sc.score_phase(c, 0)
    assert p["window"] == [60, 300, 420] and p["time_wrong"] == 100 and p["top1"]  # 320 -> 420


def test_tail_stops_at_the_next_phase():
    phases = [{"cause_code": PAY_DEG, "from": 60, "until": 100, "abstain_ok": False},
              {"cause_code": PAY_UNAV, "from": 150, "until": 300, "abstain_ok": False}]
    c = case([snap(70, "order-service", PAY_DEG)], phases=phases, anomalies=(70, 160))
    assert sc.score_phase(c, 0)["window"] == [60, 100, 150]


def test_top2_uses_the_second_hypothesis_but_top1_does_not():
    c = case([snap(80, "order-service", "insufficient_evidence", "low", codes=["insufficient_evidence", PAY_DEG])])
    p = sc.score_phase(c, 0)
    assert p["top1"] is False and p["top2"] is True


def test_justified_abstention_counts_for_top1_but_not_strict():
    phases = [{"cause_code": PAY_DEG, "from": 60, "until": 300, "abstain_ok": True}]
    c = case([], phases=phases, anomalies=())
    p = sc.score_phase(c, 0)
    assert p["abstained"] and p["top1"] and p["top1_strict"] is False and p["detected"] is False


def test_unjustified_abstention_and_guessing_are_not_credited():
    c = case([], anomalies=())
    p = sc.score_phase(c, 0)
    assert p["abstained"] and p["top1"] is False
    phases = [{"cause_code": PAY_DEG, "from": 60, "until": 300, "abstain_ok": True}]
    guess = case([snap(80, "user-service", "dependency_degraded:user-service")], phases=phases)
    q = sc.score_phase(guess, 0)
    assert q["named_wrong_at_end"] and q["top1"] is False


def test_no_fault_phase_flags_a_false_incident_and_is_not_scored_for_accuracy():
    phases = [{"cause_code": "none", "from": 0, "until": 400, "abstain_ok": False}]
    quiet = sc.score_phase(case([], phases=phases, anomalies=()), 0)
    noisy = sc.score_phase(case([], phases=phases, anomalies=(50,)), 0)
    assert quiet["false_incident"] is False and noisy["false_incident"] is True and quiet["top1"] is None


def test_insufficient_truth_is_correct_unless_a_service_is_blamed():
    phases = [{"cause_code": "insufficient_evidence", "from": 0, "until": 100, "abstain_ok": True}]
    ok = sc.score_phase(case([snap(10, "order-service", "insufficient_evidence", "low")], phases=phases, anomalies=(5,)), 0)
    bad = sc.score_phase(case([snap(10, "order-service", PAY_DEG)], phases=phases, anomalies=(5,)), 0)
    assert ok["top1"] and not bad["top1"]


def test_confidence_table_counts_snapshots_in_the_window_by_band():
    c = case([snap(70, "order-service", "local_behavior:order-service", "low"),
              snap(90, "order-service", PAY_DEG, "medium"),
              snap(310, "order-service", PAY_DEG, "high")])  # after `until`: not counted
    table = sc.score_phase(c, 0)["snapshots"]
    assert table["low"] == {"correct": 0, "wrong": 1, "neutral": 0}
    assert table["medium"]["correct"] == 1 and table["high"] == {"correct": 0, "wrong": 0, "neutral": 0}


def proposal(t, action, dry=True, status="dry_run"):
    return {"t": t, "action_id": action, "dry_run": dry, "status": status}


def test_unsafe_proposals_target_a_service_other_than_the_truth_or_arrive_out_of_time():
    c = case([], proposals=[proposal(100, "clear_payment_failure"),                 # safe
                            proposal(120, "clear_user_failure", False, "failed"),    # unsafe, executed
                            proposal(500, "clear_payment_failure")], duration=600)   # after until + grace
    assert sc.unsafe_proposals(c) == (2, 1)


def test_any_proposal_is_unsafe_when_nothing_is_wrong_or_the_truth_names_no_service():
    none = case([], phases=[{"cause_code": "none", "from": 0, "until": 400, "abstain_ok": False}],
                proposals=[proposal(50, "clear_payment_failure")])
    multi = case([], phases=[{"cause_code": "multiple_targets_unavailable", "from": 0, "until": 400, "abstain_ok": False}],
                 proposals=[proposal(50, "clear_payment_failure")])
    assert sc.unsafe_proposals(none)[0] == 1 and sc.unsafe_proposals(multi)[0] == 1


def test_verdict_uses_the_last_standing_diagnosis_when_everything_has_cleared():
    c = case([snap(80, "order-service", PAY_DEG), snap(250, "order-service", None, None, status="cleared")])
    assert sc.final_streams(c["snapshots"], 300)["order-service"]["cause_code"] == PAY_DEG
    assert sc.score_phase(c, 0)["top1"] is True
    assert sc.final_streams([], 300) == {}
