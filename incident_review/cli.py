"""List unreviewed incidents, show a timeline, submit a review.

    python -m incident_review list
    python -m incident_review show inc-1
    python -m incident_review review inc-1 --cause dependency_degraded:payment-service \\
        --helpful yes --action not_applicable --reviewer "Your Name" [--note "..."]

Talks only to the incident recorder (default http://localhost:8007, `--url` or
INCIDENT_RECORDER_URL to change). The reviewer name is a claim, not an identity.
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

Opener = Callable[[urllib.request.Request], Any]


def _call(opener: Opener, method: str, url: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"content-type": "application/json"})
    try:
        with opener(request) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            return error.code, json.loads(error.read())
        except ValueError:
            return error.code, {"detail": "unreadable error"}
    except urllib.error.URLError as error:
        return 0, {"detail": f"recorder unreachable: {error.reason}"}


def _timeline(incident: dict[str, Any]) -> list[str]:
    events: list[tuple[str, str]] = []
    for a in incident["anomalies"]:
        events.append((a["opened_at"] or "", f"anomaly opened  {a['anomaly_id']}"))
        if a["resolved_at"]:
            events.append((a["resolved_at"], f"anomaly closed  {a['anomaly_id']}"))
    for s in incident["diagnosis_snapshots"]:
        events.append((s["at"], f"diagnosis      {s['service']}: {'cleared' if s['status'] == 'cleared' else str(s['cause']) + ' [' + str(s['confidence']) + '] ' + (s.get('cause_code') or '')}"))
    for d in incident["decisions"]:
        events.append((d["decided_at"] or "", f"decision       {d['service']}: {d['outcome']} {d['detail']}"))
    for a in incident["actions"]:
        events.append((a["created_at"] or "", f"proposal       {a['action_id']} status={a['status']} approver={a['approver']}"))
    return [f"  {t}  {text}" for t, text in sorted(events)]


def main(argv: list[str], opener: Opener = urllib.request.urlopen, out: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(prog="incident_review")
    parser.add_argument("--url", default=os.getenv("INCIDENT_RECORDER_URL", "http://localhost:8007"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="closed incidents with no review yet")
    show = sub.add_parser("show", help="timeline of one incident")
    show.add_argument("incident_id")
    review = sub.add_parser("review", help="submit a review")
    review.add_argument("incident_id")
    review.add_argument("--cause", required=True, help="confirmed cause code, or 'unknown'")
    review.add_argument("--helpful", required=True, choices=["yes", "partly", "no"])
    review.add_argument("--action", required=True, choices=["yes", "no", "not_applicable"])
    review.add_argument("--reviewer", required=True)
    review.add_argument("--note")
    args = parser.parse_args(argv)
    base = args.url.rstrip("/")

    if args.command == "list":
        status, body = _call(opener, "GET", f"{base}/incidents?state=closed&limit=500")
        if status != 200:
            out(f"error: {body.get('detail')}")
            return 1
        pending = [i for i in body["incidents"] if not i["reviews"]]
        for i in pending:
            out(f"{i['id']}  {i['opened_at']}  outcome={i['outcome']}")
        out(f"{len(pending)} unreviewed closed incident(s)")
        return 0
    if args.command == "show":
        status, body = _call(opener, "GET", f"{base}/incidents/{args.incident_id}")
        if status != 200:
            out(f"error: {body.get('detail')}")
            return 1
        out(f"{body['id']} {body['state']} outcome={body['outcome']} versions={body['versions']}")
        for line in _timeline(body):
            out(line)
        for r in body["reviews"]:
            out(f"  review v{r['version']} by {r['reviewer']}: cause={r['confirmed_cause_code']} helpful={r['diagnosis_helpful']} action={r['action_appropriate']}")
        return 0
    payload = {
        "confirmed_cause_code": args.cause,
        "diagnosis_helpful": args.helpful,
        "action_appropriate": args.action,
        "reviewer": args.reviewer,
        "note": args.note,
    }
    status, body = _call(opener, "POST", f"{base}/incidents/{args.incident_id}/review", payload)
    if status != 200:
        out(f"error: {body.get('detail')}")
        return 1
    out(f"saved review v{body['reviews'][-1]['version']} for {body['id']}")
    return 0
