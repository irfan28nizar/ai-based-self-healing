"""Live comparison of the rule detector and the learned detector (needs the Compose stack).

    ADMIN_TOKEN is not needed: faults are injected through the services' own /admin/failure.
    python -m ml.compare_live --reps 2 --out ml/reports/live_comparison

For each fault the script sends steady order traffic, injects the fault on payment-service,
records the seconds until each detector first reports an active anomaly (any service), clears the
fault and waits for both detectors to go quiet. A crash is undone with `docker compose restart`
(never through the recovery agent). A final soak sends healthy traffic with no fault and counts
anomalies. Results are written as JSON and Markdown; misses are reported as misses.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time

import httpx

RULES, LEARNED, PAYMENT, ORDER = "http://localhost:8004", "http://localhost:8008", "http://localhost:8003", "http://localhost:8002"
FAULTS = {
    "crash": {"enabled": True, "mode": "crash"},
    "error": {"enabled": True, "mode": "error"},
    "dependency_unavailable": {"enabled": True, "mode": "unavailable"},
    "latency_severe": {"enabled": True, "mode": "slow", "delay_seconds": 3},
    "latency_mild": {"enabled": True, "mode": "slow", "delay_seconds": 0.4},
    "cpu": {"enabled": True, "mode": "cpu", "cpu_intensity": 0.8, "max_duration_seconds": 200},
    "memory": {"enabled": True, "mode": "memory", "memory_mb": 250, "max_duration_seconds": 200},
}


class Traffic:
    def __init__(self, per_second: int = 3):
        self.per_second, self.stop = per_second, threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        with httpx.Client(timeout=5) as client:
            while not self.stop.is_set():
                for _ in range(self.per_second):
                    try:
                        client.post(f"{ORDER}/orders", json={"user_id": "user-1", "item": "book", "amount": 10})
                    except httpx.HTTPError:
                        pass
                time.sleep(1)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


def active(client: httpx.Client, base: str) -> list[str]:
    try:
        return [a["service"] for a in client.get(f"{base}/anomalies", timeout=3).json().get("active", [])]
    except (httpx.HTTPError, ValueError):
        return []


def wait_quiet(client, limit=240) -> bool:
    end = time.time() + limit
    quiet_since = None
    while time.time() < end:
        if not active(client, RULES) and not active(client, LEARNED):
            quiet_since = quiet_since or time.time()
            if time.time() - quiet_since >= 20:
                return True
        else:
            quiet_since = None
        time.sleep(3)
    return False


def episode(client, name: str, body: dict, watch: int) -> dict:
    assert wait_quiet(client), "detectors did not settle before the fault"
    t0, first = time.time(), {"rules": None, "learned": None}
    client.post(f"{PAYMENT}/admin/failure", json=body)
    while time.time() - t0 < watch and not all(first.values()):
        for key, base in (("rules", RULES), ("learned", LEARNED)):
            if first[key] is None and active(client, base):
                first[key] = round(time.time() - t0, 1)
        time.sleep(2)
    if name == "crash":
        subprocess.run(["docker", "compose", "restart", "payment-service"], check=True, capture_output=True)
        time.sleep(8)
    else:
        client.post(f"{PAYMENT}/admin/failure", json={"enabled": False})
    return {"fault": name, "rules_seconds": first["rules"], "learned_seconds": first["learned"], "settled": wait_quiet(client)}


def soak(client, seconds: int) -> dict:
    counts = {"rules": 0, "learned": 0}
    end = time.time() + seconds
    while time.time() < end:
        for key, base in (("rules", RULES), ("learned", LEARNED)):
            counts[key] += bool(active(client, base))
        time.sleep(5)
    return {"seconds": seconds, "polls_with_active_anomaly": counts}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--watch", type=int, default=90)
    ap.add_argument("--soak", type=int, default=300)
    ap.add_argument("--out", default="ml/reports/live_comparison")
    args = ap.parse_args()
    results = []
    with httpx.Client() as client, Traffic():
        time.sleep(60)  # let the 30 s windows fill with traffic
        for rep in range(args.reps):
            for name, body in FAULTS.items():
                result = episode(client, name, body, args.watch) | {"rep": rep + 1}
                print(result, flush=True)
                results.append(result)
        soak_result = soak(client, args.soak)
    summary = {}
    for name in FAULTS:
        rows = [r for r in results if r["fault"] == name]
        summary[name] = {k: {"detected": sum(r[f"{k}_seconds"] is not None for r in rows), "of": len(rows),
                             "mttd_seconds": [r[f"{k}_seconds"] for r in rows]} for k in ("rules", "learned")}
    json.dump({"episodes": results, "summary": summary, "healthy_soak": soak_result}, open(f"{args.out}.json", "w"), indent=2)
    lines = ["| Fault | Rules detected | Rules MTTD (s) | Learned detected | Learned MTTD (s) |", "| --- | --- | --- | --- | --- |"]
    for name, s in summary.items():
        lines.append(f"| {name} | {s['rules']['detected']}/{s['rules']['of']} | {s['rules']['mttd_seconds']} | {s['learned']['detected']}/{s['learned']['of']} | {s['learned']['mttd_seconds']} |")
    lines.append(f"\nHealthy soak ({soak_result['seconds']} s, polled every 5 s): {soak_result['polls_with_active_anomaly']}")
    open(f"{args.out}.md", "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
