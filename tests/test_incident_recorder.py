import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from services.incident_recorder import main as rec
from services.recovery_controller import main as rc

T0 = datetime(2026, 12, 15, 8, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def anomaly(first_seen, status="active", resolved_at=None, service="order-service", rule="dependency_failures"):
    return {
        "id": f"{service}:{rule}", "rule": rule, "service": service, "severity": "warning",
        "status": status, "first_seen": first_seen, "resolved_at": resolved_at,
        "explanation": "free text that must never be stored",
    }


def diagnosis(cause="payment-service is failing or degraded", confidence="medium", status="diagnosed"):
    return {
        "service": "order-service", "status": status,
        "related_anomaly_ids": ["order-service:dependency_failures"],
        "hypotheses": [{
            "rank": 1, "cause": cause, "confidence": confidence,
            "explanation": "free text that must never be stored",
            "evidence": [{"signal": "failure ratio", "observed": 0.9, "threshold": 0.5, "window": "2m",
                          "promql": "sum(rate(x[2m]))", "dependency": "payment-service", "unit": "ratio"}],
        }],
    }


class World:
    """Scripted component state the recorder polls."""

    def __init__(self):
        self.active = []
        self.transitions = []
        self.diagnoses = []
        self.proposals = []
        self.decisions = []
        self.fail = set()
        self.detector_status = "healthy"


def make(tmp_path=None, **cfg):
    clock = Clock()
    world = World()
    config = rec.RecorderConfig(db_path=":memory:", **cfg)
    recorder = rec.Recorder(config=config, clock=clock, store=rec.IncidentStore(":memory:"))

    async def anomalies():
        if "detector" in world.fail:
            raise httpx.ConnectError("down")
        return {"detector_status": world.detector_status, "active": world.active, "recent_transitions": world.transitions}

    async def diagnoses():
        if "analyzer" in world.fail:
            raise httpx.ConnectError("down")
        return {"analyzer_status": "healthy", "active_diagnoses": world.diagnoses}

    async def proposals():
        if "controller" in world.fail:
            raise httpx.ConnectError("down")
        return {"controller_status": "healthy", "proposals": world.proposals}

    async def decisions():
        return {"decisions": world.decisions}

    recorder.read_anomalies, recorder.read_diagnoses = anomalies, diagnoses
    recorder.read_proposals, recorder.read_decisions = proposals, decisions
    return recorder, clock, world


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def poll_for(recorder, clock, seconds, step=10):
    for _ in range(int(seconds / step)):
        clock.advance(step)
        run(recorder.poll())


def test_no_anomaly_means_no_incident():
    recorder, clock, world = make()
    poll_for(recorder, clock, 60)
    assert recorder.store.count() == 0 and recorder.healthy


def test_incident_opens_records_and_closes_after_quiet_period():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    world.diagnoses = [diagnosis()]
    poll_for(recorder, clock, 30)
    assert recorder.current["id"] == "inc-1" and recorder.current["state"] == "open"
    world.active = []
    world.transitions = [anomaly(rec.iso(T0), "resolved", rec.iso(clock.now()))]
    poll_for(recorder, clock, 50)
    assert recorder.current is not None  # inside the 60 s quiet period
    poll_for(recorder, clock, 30)
    assert recorder.current is None
    saved = recorder.store.get("inc-1")
    assert saved["state"] == "closed" and saved["outcome"] == "self_resolved"
    assert saved["anomalies"][0]["resolved_at"] is not None
    assert saved["diagnosis_snapshots"][0]["cause"] == "payment-service is failing or degraded"
    assert saved["schema_version"] == "incident.v1"


def test_snapshot_stored_only_when_leading_hypothesis_changes():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    world.diagnoses = [diagnosis(cause="insufficient evidence", confidence="low", status="insufficient_evidence")]
    poll_for(recorder, clock, 30)
    world.diagnoses = [diagnosis()]
    poll_for(recorder, clock, 30)
    causes = [s["cause"] for s in recorder.current["diagnosis_snapshots"]]
    assert causes == ["insufficient evidence", "payment-service is failing or degraded"]


def test_stored_record_has_no_free_text_from_components():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    world.diagnoses = [diagnosis()]
    poll_for(recorder, clock, 20)
    raw = recorder.store.db.execute("SELECT data FROM incidents").fetchone()[0]
    assert "must never be stored" not in raw
    assert "explanation" not in raw


def test_values_outside_the_allowlist_are_dropped_or_sanitised():
    assert rec.clean_anomaly({"id": "x\x00y", "first_seen": "not a time"})["opened_at"] is None
    assert rec.clean_anomaly({"id": "x\x00y"})["anomaly_id"] == "xy"
    assert rec._band("certain") is None
    assert rec._n(True) is None and rec._n("5") is None
    assert len(rec._s("a" * 1000, 50)) == 50


def test_executed_actions_decide_the_outcome():
    base = {"actions": []}
    ok = {"dry_run": False, "status": "succeeded"}
    bad = {"dry_run": False, "status": "failed"}
    unknown = {"dry_run": False, "status": "unknown"}
    dry = {"dry_run": True, "status": "dry_run"}
    assert rec.compute_outcome({"actions": [dry]}, "normal") == "self_resolved"
    assert rec.compute_outcome({"actions": [ok]}, "normal") == "resolved_after_action"
    assert rec.compute_outcome({"actions": [bad]}, "normal") == "action_failed"
    assert rec.compute_outcome({"actions": [unknown]}, "normal") == "action_failed"
    assert rec.compute_outcome({"actions": [bad, ok]}, "normal") == "resolved_after_action"
    assert rec.compute_outcome(base, "monitoring_lost") == "monitoring_lost"
    assert rec.compute_outcome(base, "max_open") == "unresolved_at_close"


def test_actions_and_decisions_are_linked_to_the_incident():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    world.diagnoses = [diagnosis()]
    world.decisions = [{"service": "order-service", "outcome": "denied", "detail": "confidence_medium_not_in_allowlist",
                        "decided_at": rec.iso(clock.now() + timedelta(seconds=5))}]
    world.proposals = [{
        "proposal_id": "p1", "action_id": "clear_payment_failure", "service": "order-service", "status": "succeeded",
        "dry_run": False, "confidence": "high", "cause": "payment-service is unavailable",
        "created_at": rec.iso(clock.now() + timedelta(seconds=5)), "approved_at": rec.iso(clock.now() + timedelta(seconds=9)),
        "approver": "asha", "completed_at": rec.iso(clock.now() + timedelta(seconds=30)), "result": "succeeded",
        "verification_evidence": {"query": "q", "liveness_query": "up", "target": 0.0, "observed": 0.0,
                                  "observed_liveness": 1.0, "window_seconds": 60},
    }]
    poll_for(recorder, clock, 30)
    world.active, world.proposals[0]["status"] = [], "succeeded"
    poll_for(recorder, clock, 90)
    saved = recorder.store.get("inc-1")
    assert saved["outcome"] == "resolved_after_action"
    assert saved["actions"][0]["approver"] == "asha"
    assert saved["actions"][0]["verification"]["observed_liveness"] == 1.0
    assert saved["decisions"][0]["detail"] == "confidence_medium_not_in_allowlist"


def test_pending_proposal_keeps_the_incident_open():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    world.active = []
    world.proposals = [{"proposal_id": "p1", "action_id": "a", "service": "order-service", "status": "pending",
                        "dry_run": False, "created_at": rec.iso(clock.now())}]
    poll_for(recorder, clock, 120)
    assert recorder.current is not None


@pytest.mark.parametrize("source", ["detector", "analyzer", "controller"])
def test_unavailable_source_never_invents_or_closes_incidents(source):
    recorder, clock, world = make()
    world.fail = {source}
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 60)
    assert recorder.store.count() == 0
    assert not recorder.healthy and source in recorder.source_errors


def test_source_loss_during_an_incident_records_a_gap_and_keeps_it_open():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    world.fail = {"analyzer"}
    poll_for(recorder, clock, 60)
    assert recorder.current is not None
    gaps = recorder.current["gaps"]
    assert len(gaps) == 1 and gaps[0]["sources"] == ["analyzer"]
    world.fail = set()
    poll_for(recorder, clock, 10)
    assert recorder.healthy


def test_prolonged_source_loss_closes_as_monitoring_lost():
    recorder, clock, world = make(source_loss_close_seconds=100)
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    world.fail = {"controller"}
    poll_for(recorder, clock, 120)
    assert recorder.current is None
    assert recorder.store.get("inc-1")["outcome"] == "monitoring_lost"


def test_unhealthy_component_status_counts_as_source_loss():
    recorder, clock, world = make()
    world.detector_status = "unhealthy"
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 30)
    assert recorder.store.count() == 0 and "detector" in recorder.source_errors


def test_long_incident_is_closed_as_unresolved():
    recorder, clock, world = make(max_open_seconds=100)
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 150)
    assert recorder.store.list("closed")[0]["outcome"] == "unresolved_at_close"


def test_restart_resumes_the_open_incident(tmp_path):
    db = str(tmp_path / "i.db")
    clock, world = Clock(), World()
    first = rec.Recorder(config=rec.RecorderConfig(db_path=db), clock=clock, store=rec.IncidentStore(db))

    async def anomalies():
        return {"detector_status": "healthy", "active": world.active, "recent_transitions": []}

    async def diagnoses():
        return {"analyzer_status": "healthy", "active_diagnoses": []}

    async def proposals():
        return {"controller_status": "healthy", "proposals": []}

    async def decisions():
        return {"decisions": []}

    first.read_anomalies, first.read_diagnoses, first.read_proposals, first.read_decisions = anomalies, diagnoses, proposals, decisions
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(first, clock, 20)
    assert first.current["id"] == "inc-1"
    second = rec.Recorder(config=rec.RecorderConfig(db_path=db), clock=clock, store=rec.IncidentStore(db))
    assert second.current["id"] == "inc-1"


def test_retention_by_count_and_age_deletes_only_closed_incidents():
    store = rec.IncidentStore(":memory:")

    def record(seq, opened, state="closed"):
        store.save({"id": f"inc-{seq}", "seq": seq, "opened_at": opened, "closed_at": opened, "state": state, "outcome": "self_resolved"})

    now = T0
    record(1, rec.iso(now - timedelta(days=40)))
    record(2, rec.iso(now - timedelta(days=1)))
    record(3, rec.iso(now - timedelta(hours=2)))
    record(4, rec.iso(now - timedelta(hours=1)), state="open")
    assert store.sweep(now, max_count=500, max_days=30) == 1
    assert store.get("inc-1") is None
    assert store.sweep(now, max_count=3, max_days=30) == 0  # 3 left, at the limit
    record(5, rec.iso(now))
    assert store.sweep(now, max_count=3, max_days=30) == 1
    assert store.get("inc-2") is None and store.get("inc-4")["state"] == "open"
    audit = store.db.execute("SELECT event FROM recorder_audit").fetchall()
    assert audit and all(e[0] == "retention_sweep" for e in audit)


def test_api_endpoints_serve_stored_incidents(monkeypatch):
    from fastapi.testclient import TestClient

    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    monkeypatch.setattr(rec, "recorder", recorder)
    client = TestClient(rec.app)
    assert client.get("/incidents/inc-1").json()["state"] == "open"
    assert client.get("/incidents/nope").status_code == 404
    assert client.get("/incidents?state=bad").status_code == 422
    assert len(client.get("/incidents?state=open").json()["incidents"]) == 1
    assert client.get("/health").status_code == 200


# ---- controller additions (approver and decisions) -------------------------
def pending(controller, proposal_id="p1"):
    controller.proposals[proposal_id] = {
        "proposal_id": proposal_id, "service": "order-service", "action_id": "clear_payment_failure",
        "status": "pending", "dry_run": False, "created_at": rc.iso(rc.now()),
        "expires_at": rc.iso(rc.now() + timedelta(seconds=120)), "approved_at": None,
    }


def test_approver_is_stored_audited_and_defaults_to_unspecified():
    controller = rc.Controller(config=rc.ControllerConfig.from_globals())
    pending(controller, "p1")
    pending(controller, "p2")
    assert controller.approve("p1", "Asha N.")["approver"] == "Asha N."
    assert controller.approve("p2")["approver"] == "unspecified"
    assert "approver=Asha N." in [a["detail"] for a in controller.audit if a["event"] == "approved"][0]


@pytest.mark.parametrize("bad", ["", "  ", "x" * 41, "a@b.com", "name;rm", "<script>"])
def test_invalid_approver_is_rejected_and_proposal_stays_pending(bad):
    controller = rc.Controller(config=rc.ControllerConfig.from_globals())
    pending(controller)
    with pytest.raises(ValueError, match="invalid_approver"):
        controller.approve("p1", bad)
    assert controller.proposals["p1"]["status"] == "pending"


def test_decisions_are_recorded_only_when_they_change():
    controller = rc.Controller(config=rc.ControllerConfig.from_globals())
    for _ in range(5):
        controller._note_decision("order-service", "denied", "confidence_medium_not_in_allowlist", T0)
    controller._note_decision("order-service", "proposed", "clear_payment_failure", T0)
    controller._note_decision("user-service", "denied", "confidence_medium_not_in_allowlist", T0)
    assert [d["outcome"] for d in controller.decisions] == ["denied", "proposed", "denied"]


def test_recorder_stores_cause_codes_and_the_versions_that_produced_them():
    recorder, clock, world = make()
    stamp = {"rules_version": "rca-rules.1", "config_hash": "559c0c4a"}
    anomaly_payload = anomaly(rec.iso(clock.now()))
    anomaly_payload.update(rules_version="detector-rules.1", config_hash="3eb35185")
    world.active = [anomaly_payload]
    d = diagnosis()
    d.update(stamp)
    d["hypotheses"][0]["cause_code"] = "dependency_degraded:payment-service"
    world.diagnoses = [d]
    poll_for(recorder, clock, 20)
    snap = recorder.current["diagnosis_snapshots"][0]
    assert snap["cause_code"] == "dependency_degraded:payment-service"
    assert snap["rules_version"] == "rca-rules.1" and snap["config_hash"] == "559c0c4a"
    assert recorder.current["anomalies"][0]["rules_version"] == "detector-rules.1"


def test_unexpected_code_and_version_shapes_are_dropped():
    assert rec._code("dependency_degraded:payment-service") == "dependency_degraded:payment-service"
    assert rec._code("DROP TABLE; --") is None and rec._code(5) is None
    assert rec._stamp({"rules_version": "rca rules!", "config_hash": "zzzz"}) == {"rules_version": None, "config_hash": None}


def test_each_distinct_component_version_is_listed_once_when_rules_change_mid_incident():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    incident = recorder.current
    for version in ("rca-rules.1", "rca-rules.1", "rca-rules.2"):
        recorder._note_versions(incident, "analyzer", {"rules_version": version, "config_hash": "559c0c4a"})
    assert incident["versions"]["analyzer"] == ["rca-rules.1@559c0c4a", "rca-rules.2@559c0c4a"]


def test_a_diagnosis_that_disappears_is_marked_cleared_once():
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    world.diagnoses = [diagnosis()]
    poll_for(recorder, clock, 20)
    world.diagnoses = []
    poll_for(recorder, clock, 30)
    snaps = recorder.current["diagnosis_snapshots"]
    assert [s["status"] for s in snaps] == ["diagnosed", "cleared"]
    assert snaps[1]["cause_code"] is None and snaps[1]["service"] == "order-service"
    world.diagnoses = [diagnosis()]
    poll_for(recorder, clock, 20)
    assert [s["status"] for s in recorder.current["diagnosis_snapshots"]] == ["diagnosed", "cleared", "diagnosed"]


def test_open_incident_gauge_follows_the_incident_lifecycle():
    recorder, clock, world = make()
    assert rec.REC_OPEN._value.get() == 0
    world.active = [anomaly(rec.iso(clock.now()))]
    poll_for(recorder, clock, 20)
    assert recorder.current is not None and rec.REC_OPEN._value.get() == 1
    world.active = []
    poll_for(recorder, clock, 90)
    assert recorder.current is None and rec.REC_OPEN._value.get() == 0


def test_the_recorder_cannot_approve_or_execute_anything():
    """Phase 7 leaves recovery authorization where it was: the recorder only reads other services."""
    from pathlib import Path

    posts = sorted(r.path for r in rec.app.routes if "POST" in getattr(r, "methods", ()))
    assert posts == ["/incidents/{incident_id}/review"]
    source = Path(rec.__file__).read_text()
    for forbidden in ("/approve", "admin/failure", "call_action", "client.post", "client.put", "client.delete", "client.request"):
        assert forbidden not in source, forbidden
    assert source.count("client.get(") == 1  # the single read helper
