"""Measure every fault and recovery strategy on the live Compose stack.

    python -m calibration.live_runs --reps 2 --out calibration/measurements.json

Needs the stack up and the three services reachable on ports 8001-8003. For each fault class and
candidate strategy: send steady order traffic, inject the fault on payment-service, apply the
strategy 15 s later through the same endpoint the controller uses (a restart is the very command the
recovery agent runs), and record per second how many requests were bad (HTTP 5xx, an error, or slower
than 1 s) for 45 s. Faults and mitigations are always cleared afterwards. Nothing here goes through
the controller or the agent, so no approval is involved.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

from strategy.catalogue import CANDIDATES

ORDER, PAYMENT = "http://localhost:8002", "http://localhost:8003"
RATE = 4  # orders per second
SLOW_SECONDS = 1.0
PRE, WINDOW = 15, 45  # seconds of fault before the action, seconds observed after it

INJECT = {
    "crash": {"enabled": True, "mode": "crash"},
    "error": {"enabled": True, "mode": "error"},
    "latency": {"enabled": True, "mode": "slow", "delay_seconds": 3},
    "dependency": {"enabled": True, "mode": "unavailable"},
    "cpu": {"enabled": True, "mode": "cpu", "cpu_intensity": 0.8, "max_duration_seconds": 200},
    "memory": {"enabled": True, "mode": "memory", "memory_mb": 250, "max_duration_seconds": 200},
}


class Traffic:
    """Steady orders; each request lands in the bucket of the second it was sent."""

    def __init__(self):
        self.buckets: dict[int, list[bool]] = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.pool = ThreadPoolExecutor(max_workers=24)
        self.thread = threading.Thread(target=self.run, daemon=True)

    def one(self, second: int) -> None:
        started = time.monotonic()
        try:
            reply = httpx.post(f"{ORDER}/orders", json={"user_id": "user-1", "item": "book", "amount": 10}, timeout=8)
            bad = reply.status_code >= 500 or (time.monotonic() - started) > SLOW_SECONDS
        except httpx.HTTPError:
            bad = True
        with self.lock:
            self.buckets.setdefault(second, []).append(bad)

    def run(self) -> None:
        origin = time.monotonic()
        while not self.stop.is_set():
            second = int(time.monotonic() - origin)
            for _ in range(RATE):
                self.pool.submit(self.one, second)
            self.origin_second = second
            time.sleep(1)

    def start(self) -> float:
        self.wall0 = time.time()
        self.thread.start()
        return self.wall0

    def finish(self) -> None:
        self.stop.set()
        self.thread.join()
        self.pool.shutdown(wait=True)

    def badness(self, first: int, last: int) -> list[float]:
        with self.lock:
            return [statistics.fmean(self.buckets.get(s, [True])) for s in range(first, last)]


def post(client: httpx.Client, url: str, body: dict) -> bool:
    try:
        return client.post(url, json=body, timeout=5).is_success
    except httpx.HTTPError:
        return False


def healthy(client: httpx.Client) -> bool:
    try:
        return client.get(f"{PAYMENT}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


COMPOSE_FILE = "docker-compose.yml"


def set_compose_file(path: str) -> None:
    global COMPOSE_FILE
    COMPOSE_FILE = path


def restart_payment() -> float:
    """The command the recovery agent runs. Returns seconds until the service answers again."""
    started = time.monotonic()
    subprocess.run(["docker", "compose", "-f", COMPOSE_FILE, "restart", "-t", "10", "payment-service"], check=True, capture_output=True)
    with httpx.Client() as client:
        while not healthy(client) and time.monotonic() - started < 60:
            time.sleep(0.25)
    return round(time.monotonic() - started, 2)


def apply(client: httpx.Client, strategy: str) -> float | None:
    if strategy == "clear":
        post(client, f"{PAYMENT}/admin/failure", {"enabled": False})
    elif strategy == "restart":
        return restart_payment()
    elif strategy == "shed_load":
        post(client, f"{PAYMENT}/admin/mitigation", {"kind": "shed_load", "shed_fraction": 0.5, "max_duration_seconds": 120})
    elif strategy == "throttle":
        post(client, f"{PAYMENT}/admin/mitigation", {"kind": "throttle", "max_duration_seconds": 120})
    elif strategy == "fail_fast":
        post(client, f"{ORDER}/admin/mitigation", {"kind": "fail_fast", "max_duration_seconds": 120})
    return None


def clean_up(client: httpx.Client) -> None:
    if not healthy(client):
        restart_payment()
    post(client, f"{PAYMENT}/admin/failure", {"enabled": False})
    for base in (PAYMENT, ORDER):
        post(client, f"{base}/admin/mitigation", {"kind": "none"})


def episode(client: httpx.Client, fault: str, strategy: str, rep: int) -> dict:
    traffic = Traffic()
    traffic.start()
    time.sleep(10)  # healthy traffic first
    injected = int(traffic.origin_second) + 1
    post(client, f"{PAYMENT}/admin/failure", INJECT[fault])
    time.sleep(PRE)
    acted = injected + PRE
    downtime = apply(client, strategy)
    time.sleep(WINDOW)
    traffic.finish()
    clean_up(client)
    before = traffic.badness(injected + 5, acted)
    series = traffic.badness(acted, acted + WINDOW)
    return {"fault_class": fault, "strategy": strategy, "rep": rep, "rate": RATE,
            "fault_badness": round(statistics.fmean(before), 3), "series": [round(v, 3) for v in series],
            "downtime_s": downtime}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reps", type=int, default=2)
    parser.add_argument("--out", default="calibration/measurements.json")
    parser.add_argument("--only", default="", help="comma list of fault classes (default all)")
    parser.add_argument("--compose-file", default="docker-compose.yml", help="the stack's docker-compose.yml (its folder names the project)")
    args = parser.parse_args()
    set_compose_file(args.compose_file)
    faults = [f for f in INJECT if not args.only or f in args.only.split(",")]
    episodes = []
    with httpx.Client() as client:
        clean_up(client)
        for rep in range(1, args.reps + 1):
            for fault in faults:
                for strategy in CANDIDATES[fault]:
                    result = episode(client, fault, strategy, rep)
                    episodes.append(result)
                    print(fault, strategy, rep, "before", result["fault_badness"], "tail", result["series"][-5:], "down", result["downtime_s"], flush=True)
                    time.sleep(20)  # let the detectors and metrics settle between runs
    json.dump({"started": time.time(), "rate": RATE, "pre_seconds": PRE, "window_seconds": WINDOW, "episodes": episodes},
              open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
