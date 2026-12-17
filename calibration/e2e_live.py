"""End-to-end live runs of the whole loop (needs the stack in live mode and the host agent).

    ADMIN_TOKEN=... python -m calibration.e2e_live --reps 2 --out calibration/e2e.json --compose-file <path>

The stack must be started with RC_DRY_RUN=false, RC_ALLOWED_CONFIDENCE=high,medium and a short
RC_COOLDOWN_SECONDS (for example 20), and the recovery agent must be running. For each fault the
script plays the human approver: it injects the fault under steady traffic, waits for the controller
to propose, approves the proposal with the admin token, and waits for verification. It records when
each stage happened, whether recovery was verified, how many requests failed, and the twin's
prediction beside the measurement. Faults that are never detected are reported as undetected.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import time

import httpx

from calibration import live_runs
from calibration.live_runs import INJECT, ORDER, PAYMENT, Traffic, clean_up, healthy, post

CONTROLLER, RULES, LEARNED = "http://localhost:8006", "http://localhost:8004", "http://localhost:8008"
DETECT_LIMIT, PROPOSAL_LIMIT, VERIFY_LIMIT, SETTLE = 150, 120, 120, 30


def active_services(client: httpx.Client, base: str) -> bool:
    try:
        return bool(client.get(f"{base}/anomalies", timeout=3).json().get("active"))
    except (httpx.HTTPError, ValueError):
        return False


def proposals(client: httpx.Client) -> list[dict]:
    try:
        return client.get(f"{CONTROLLER}/proposals", timeout=3).json().get("proposals", [])
    except (httpx.HTTPError, ValueError):
        return []


OPEN = ("dry_run", "pending", "approved", "executing")


def wait_quiet(client: httpx.Client, limit: int = 300) -> bool:
    """The rule detector silent and no open proposal for payment for 30 s, so nothing left over can be mistaken for the fault."""
    quiet_since, end = None, time.time() + limit
    while time.time() < end:
        # Only payment matters here: the learned detector's resource forest keeps flagging services whose memory
        # has not warmed up to the training baseline, and those proposals (never approved) must not block the run.
        busy = active_services(client, RULES) or any(p["status"] in OPEN and p.get("target_service") == "payment-service" for p in proposals(client))
        if busy:
            quiet_since = None
        else:
            quiet_since = quiet_since or time.time()
            if time.time() - quiet_since >= 30:
                return True
        time.sleep(3)
    return False


def run_one(client: httpx.Client, fault: str, token: str) -> dict:
    # Traffic first: an idle stack looks unusual to the learned detector, so "quiet" must be judged under load.
    traffic = Traffic()
    traffic.start()
    if not wait_quiet(client):
        traffic.finish()
        raise SystemExit("the stack did not settle before the fault; stopping instead of mixing runs")
    known = {p["proposal_id"] for p in proposals(client)}
    time.sleep(5)
    injected_second = int(traffic.origin_second) + 1
    t0 = time.time()
    post(client, f"{PAYMENT}/admin/failure", INJECT[fault])
    seen = {"rules": None, "learned": None, "proposal": None, "approved": None, "done": None}
    proposal = None
    while time.time() - t0 < DETECT_LIMIT + PROPOSAL_LIMIT + VERIFY_LIMIT:
        now = round(time.time() - t0, 1)
        for key, base in (("rules", RULES), ("learned", LEARNED)):
            if seen[key] is None and active_services(client, base):
                seen[key] = now
        if proposal is None:
            # Only a proposal made after the injection and aimed at the faulty service is approved;
            # anything else is left to expire and counted in `other_proposals`.
            fresh = [p for p in proposals(client) if p["proposal_id"] not in known and p["status"] == "pending"
                     and p.get("target_service") == "payment-service"]
            if fresh:
                proposal, seen["proposal"] = fresh[0], now
                reply = client.post(f"{CONTROLLER}/proposals/{proposal['proposal_id']}/approve",
                                    headers={"Authorization": f"Bearer {token}"}, json={"approver": "e2e-script"}, timeout=5)
                seen["approved"] = round(time.time() - t0, 1) if reply.is_success else None
        else:
            current = next((p for p in proposals(client) if p["proposal_id"] == proposal["proposal_id"]), proposal)
            if current["status"] in ("succeeded", "failed", "unknown", "denied"):
                proposal, seen["done"] = current, round(time.time() - t0, 1)
                break
        if proposal is None and now > DETECT_LIMIT + PROPOSAL_LIMIT:
            break
        time.sleep(2)
    time.sleep(10)  # a little healthy-looking time after recovery for the traffic record
    traffic.finish()
    clean_up(client)
    series = traffic.badness(injected_second, int(injected_second + (time.time() - t0)))
    detected = [v for v in (seen["rules"], seen["learned"]) if v is not None]
    result = {
        "fault_class": fault, "detected": bool(detected), "first_detection_seconds": min(detected) if detected else None,
        "rules_seconds": seen["rules"], "learned_seconds": seen["learned"],
        "proposal_seconds": seen["proposal"], "approved_seconds": seen["approved"], "verified_seconds": seen["done"],
        "action_id": proposal["action_id"] if proposal else None,
        "status": proposal["status"] if proposal else "no_proposal",
        "winner": (proposal or {}).get("strategy", {}).get("winner"),
        "prediction": (proposal or {}).get("prediction"),
        "other_proposals": [p["action_id"] for p in proposals(client) if p["proposal_id"] not in known and (proposal is None or p["proposal_id"] != proposal["proposal_id"])],
        "mttr_seconds": round(seen["done"] - min(detected), 1) if detected and seen["done"] else None,
        "failed_requests": round(sum(series) * live_runs.RATE, 1), "bad_seconds": sum(1 for v in series if v >= 0.02),
    }
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reps", type=int, default=2)
    parser.add_argument("--out", default="calibration/e2e.json")
    parser.add_argument("--compose-file", default="docker-compose.yml")
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    live_runs.set_compose_file(args.compose_file)
    token = os.environ["ADMIN_TOKEN"]
    faults = [f for f in INJECT if not args.only or f in args.only.split(",")]
    runs = []
    with httpx.Client() as client:
        clean_up(client)
        for rep in range(1, args.reps + 1):
            for fault in faults:
                result = run_one(client, fault, token) | {"rep": rep}
                runs.append(result)
                print(result, flush=True)
                json.dump({"started": time.time(), "runs": runs}, open(args.out, "w"), indent=1)
                time.sleep(SETTLE)
    json.dump({"started": time.time(), "runs": runs}, open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
