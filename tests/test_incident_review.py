import io
import json
import urllib.error
from datetime import timedelta
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from incident_review.cli import main as cli_main
from services.incident_recorder import main as rec
from tests.test_incident_recorder import anomaly, diagnosis, make, poll_for

GOOD = {
    "confirmed_cause_code": "dependency_degraded:payment-service",
    "diagnosis_helpful": "yes",
    "action_appropriate": "not_applicable",
    "reviewer": "Asha N.",
    "note": "Matches the injected fault.",
}


@pytest.fixture
def served(monkeypatch):
    """A recorder holding one closed (inc-1) and one open incident (inc-2)."""
    recorder, clock, world = make()
    world.active = [anomaly(rec.iso(clock.now()))]
    d = diagnosis()
    d["hypotheses"][0]["cause_code"] = "dependency_degraded:payment-service"
    world.diagnoses = [d]
    poll_for(recorder, clock, 20)
    world.active = []
    poll_for(recorder, clock, 90)
    assert recorder.store.get("inc-1")["state"] == "closed"
    world.active = [anomaly(rec.iso(clock.now()), service="user-service", rule="elevated_error_rate")]
    poll_for(recorder, clock, 20)
    monkeypatch.setattr(rec, "recorder", recorder)
    return TestClient(rec.app), recorder


def test_review_is_stored_with_history_and_latest_wins(served):
    client, recorder = served
    first = client.post("/incidents/inc-1/review", json=GOOD)
    assert first.status_code == 200 and first.json()["reviews"][0]["version"] == 1
    second = client.post("/incidents/inc-1/review", json={**GOOD, "confirmed_cause_code": "insufficient_evidence", "diagnosis_helpful": "no"})
    reviews = second.json()["reviews"]
    assert [r["version"] for r in reviews] == [1, 2]
    assert reviews[0]["confirmed_cause_code"] == "dependency_degraded:payment-service"
    assert recorder.store.get("inc-1")["reviews"][-1]["diagnosis_helpful"] == "no"
    events = [e[0] for e in recorder.store.db.execute("SELECT event FROM recorder_audit")]
    assert events.count("review") == 2


def test_open_or_unknown_incident_cannot_be_reviewed(served):
    client, _ = served
    assert client.post("/incidents/inc-2/review", json=GOOD).status_code == 409
    assert client.post("/incidents/nope/review", json=GOOD).status_code == 404


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"confirmed_cause_code": "payment is on fire"}, "invalid_cause_code"),
        ({"confirmed_cause_code": "dependency_degraded:order-service"}, "invalid_cause_code"),
        ({"diagnosis_helpful": "maybe"}, "invalid_diagnosis_helpful"),
        ({"action_appropriate": "sure"}, "invalid_action_appropriate"),
        ({"reviewer": "a@b.com"}, "invalid_reviewer"),
        ({"reviewer": ""}, "invalid_reviewer"),
        ({"note": "x" * 501}, "note_too_long"),
        ({"note": "mail me at asha@example.com"}, "note_looks_like_personal_data"),
        ({"note": "card 4111111111111111"}, "note_looks_like_personal_data"),
        ({"note": "bad\x00char"}, "note_has_control_characters"),
    ],
)
def test_invalid_reviews_are_rejected_and_nothing_is_saved(served, change, reason):
    client, recorder = served
    response = client.post("/incidents/inc-1/review", json={**GOOD, **change})
    assert response.status_code == 422 and response.json()["detail"] == reason
    assert recorder.store.get("inc-1")["reviews"] == []


def test_unknown_cause_is_a_valid_label_and_note_is_optional(served):
    client, _ = served
    body = {k: v for k, v in GOOD.items() if k != "note"}
    body["confirmed_cause_code"] = "unknown"
    assert client.post("/incidents/inc-1/review", json=body).json()["reviews"][0]["note"] is None


def test_review_count_is_capped(served):
    client, _ = served
    for _ in range(rec.MAX_REVIEWS):
        assert client.post("/incidents/inc-1/review", json=GOOD).status_code == 200
    assert client.post("/incidents/inc-1/review", json=GOOD).status_code == 409


def test_export_contains_only_reviewed_closed_incidents_without_the_note(served):
    client, _ = served
    assert client.get("/incidents/export?reviewed=true").json()["cases"] == []
    client.post("/incidents/inc-1/review", json=GOOD)
    cases = client.get("/incidents/export?reviewed=true").json()["cases"]
    assert [c["incident_id"] for c in cases] == ["inc-1"]
    case = cases[0]
    assert case["source"] == "reviewed_live"
    assert case["truth"]["cause_code"] == "dependency_degraded:payment-service"
    assert case["truth"]["reviewer"] == "Asha N."
    assert "Matches the injected fault" not in json.dumps(case)
    assert case["diagnosis_snapshots"][0]["cause_code"] == "dependency_degraded:payment-service"
    assert client.get("/incidents/export?reviewed=false").status_code == 422


def test_labels_are_not_exposed_as_prometheus_labels(served):
    client, _ = served
    client.post("/incidents/inc-1/review", json=GOOD)
    metrics = client.get("/metrics").text
    assert "\nrec_reviews_total " in metrics
    assert "dependency_degraded" not in metrics and "Asha" not in metrics


# ---- terminal helper --------------------------------------------------------
class FakeResponse(io.BytesIO):
    def __init__(self, status, payload):
        super().__init__(json.dumps(payload).encode())
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener_for(client):
    def opener(request):
        path = urlparse(request.full_url)
        target = path.path + (f"?{path.query}" if path.query else "")
        body = json.loads(request.data) if request.data else None
        response = client.request(request.get_method(), target, json=body)
        if response.status_code >= 400:
            raise urllib.error.HTTPError(request.full_url, response.status_code, "err", {}, io.BytesIO(response.content))
        return FakeResponse(response.status_code, response.json())

    return opener


def run_cli(client, *argv):
    lines = []
    code = cli_main(list(argv), opener=opener_for(client), out=lines.append)
    return code, lines


def test_cli_lists_shows_and_reviews(served):
    client, _ = served
    code, lines = run_cli(client, "list")
    assert code == 0 and lines[0].startswith("inc-1") and "1 unreviewed" in lines[-1]
    code, lines = run_cli(client, "show", "inc-1")
    assert code == 0 and any("anomaly opened" in line for line in lines) and any("payment-service is failing" in line for line in lines)
    code, lines = run_cli(client, "review", "inc-1", "--cause", "dependency_degraded:payment-service", "--helpful", "yes", "--action", "not_applicable", "--reviewer", "Asha N.")
    assert code == 0 and "saved review v1" in lines[0]
    code, lines = run_cli(client, "list")
    assert "0 unreviewed" in lines[-1]


def test_cli_reports_server_errors_and_unreachable_recorder(served):
    client, _ = served
    code, lines = run_cli(client, "review", "inc-1", "--cause", "bogus", "--helpful", "yes", "--action", "yes", "--reviewer", "Asha")
    assert code == 1 and lines == ["error: invalid_cause_code"]

    def unreachable(_request):
        raise urllib.error.URLError("refused")

    out = []
    assert cli_main(["list"], opener=unreachable, out=out.append) == 1
    assert "unreachable" in out[0]
