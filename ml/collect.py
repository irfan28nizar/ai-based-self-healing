"""Collect healthy-behaviour training data from a running Prometheus.

    python -m ml.collect --start <epoch> --end <epoch> --out ml/data/healthy.csv

One row per service per 10 s step, with the features from ml/features.py. Run it only over a
period in which the stack was healthy (no injected fault, no restart); the first minutes
after start-up are skipped with --skip-first.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

import httpx

from ml.features import FEATURE_NAMES, SERVICES, clean, expressions

STEP_SECONDS = 10


def query_range(client: httpx.Client, base_url: str, expression: str, start: float, end: float) -> dict[float, float]:
    reply = client.get(
        f"{base_url}/api/v1/query_range",
        params={"query": expression, "start": start, "end": end, "step": STEP_SECONDS},
    )
    reply.raise_for_status()
    body = reply.json()
    if body.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {expression}")
    result = body["data"]["result"]
    if not result:
        return {}
    return {float(t): clean(v) for t, v in result[0]["values"]}


def collect(base_url: str, start: float, end: float) -> list[dict[str, float | str]]:
    rows: list[dict[str, float | str]] = []
    with httpx.Client(timeout=30) as client:
        for service in SERVICES:
            series = {name: query_range(client, base_url, expr, start, end) for name, expr in expressions(service).items()}
            timestamps = sorted(set().union(*(s.keys() for s in series.values())))
            for t in timestamps:
                row: dict[str, float | str] = {"timestamp": t, "service": service}
                for name in FEATURE_NAMES:
                    row[name] = series[name].get(t, 0.0)
                rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--start", type=float, required=True, help="epoch seconds")
    parser.add_argument("--end", type=float, required=True, help="epoch seconds")
    parser.add_argument("--skip-first", type=float, default=180, help="seconds of warm-up to drop")
    parser.add_argument("--out", default="ml/data/healthy.csv")
    args = parser.parse_args(argv)
    rows = collect(args.prometheus.rstrip("/"), args.start + args.skip_first, args.end)
    if not rows:
        print("no data returned", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["timestamp", "service", *FEATURE_NAMES])
        writer.writeheader()
        for row in rows:
            writer.writerow({k: (round(v, 6) if isinstance(v, float) else v) for k, v in row.items()})
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    print(json.dumps({"rows": len(rows), "sha256": digest, "out": str(out)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
