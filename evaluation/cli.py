"""``python -m evaluation {run,baseline,compare}``.

    python -m evaluation run --set synthetic [--set-config detector.alert_for_seconds=10]
    python -m evaluation run --set reviewed --input export.json
    python -m evaluation baseline
    python -m evaluation compare
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from evaluation import BANNER
from evaluation.cases import reviewed_cases, synthetic_case
from evaluation.report import build_report, compare, dumps, to_markdown
from evaluation.scoring import score_case
from services.anomaly_detector import main as detector_module
from services.recovery_controller import main as controller_module
from services.root_cause_analyzer import main as analyzer_module
from simulator.cli import apply_sets, parse_sets, select
from simulator.harness import run_scenario
from simulator.loader import load_all

DEFAULT_BASELINE = Path(__file__).parent / "baselines" / "v1" / "synthetic.json"
DEFAULT_OUT = Path(__file__).parent / "out"


def rules_versions() -> dict[str, str]:
    return {
        "detector": detector_module.RULES_VERSION,
        "analyzer": analyzer_module.RULES_VERSION,
        "controller": controller_module.RULES_VERSION,
    }


def synthetic_report(names: list[str], sets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    scored = []
    for scenario in select(load_all(), names):
        if not scenario.truth:
            raise SystemExit(f"scenario {scenario.name!r} has no [[truth]] block")
        scenario = apply_sets(scenario, sets)
        scored.append(score_case(synthetic_case(scenario, run_scenario(scenario))))
    return build_report("synthetic", scored, rules_versions(), {"overrides": sets} if sets else None)


def reviewed_report(path: str) -> dict[str, Any]:
    export = json.loads(Path(path).read_text())
    cases, skipped = reviewed_cases(export)
    return build_report("reviewed", [score_case(c) for c in cases], rules_versions(), {"skipped_unknown_label": skipped})


def cmd_run(args) -> int:
    if args.set == "reviewed":
        if not args.input:
            raise SystemExit("--set reviewed needs --input <export.json> (from GET /incidents/export?reviewed=true)")
        report = reviewed_report(args.input)
    else:
        print(BANNER)
        report = synthetic_report(args.cases, parse_sets(args.override))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{report['set']}.json").write_text(dumps(report))
    (out / f"{report['set']}.md").write_text(to_markdown(report))
    s = report["summary"]
    print(f"{report['set']}: {s['cases']} cases, top-1 {s['top1']['rate']}, time wrong {s['time_wrong']['total_seconds']}s, unsafe proposals {s['unsafe']['proposals']}")
    print(f"wrote {out / (report['set'] + '.json')}")
    return 0


def cmd_baseline(args) -> int:
    print(BANNER)
    path = Path(args.write)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps(synthetic_report([], {})))
    print(f"wrote baseline to {path}")
    return 0


def cmd_compare(args) -> int:
    print(BANNER)
    path = Path(args.baseline)
    stored = json.loads(path.read_text()) if path.exists() else None
    diffs, regressions = compare(stored, synthetic_report(args.cases, parse_sets(args.override)))
    if not diffs:
        print("no differences from baseline")
        return 0
    print("\n".join(diffs))
    if regressions:
        print(f"REGRESSION: {len(regressions)} metric(s) got worse:\n  " + "\n  ".join(regressions))
    else:
        print("No metric got worse, but the result changed: review the diff and update the baseline deliberately.")
    print(f"{len(diffs)} difference(s) from baseline")
    return 1


def main(argv: list[str] | None = None) -> int:
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(prog="python -m evaluation")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run")
    run.add_argument("--set", choices=["synthetic", "reviewed"], default="synthetic")
    run.add_argument("--input", help="export file for --set reviewed")
    run.add_argument("--out", default=str(DEFAULT_OUT))
    run.add_argument("cases", nargs="*", help="scenario names (synthetic only; default all)")
    run.add_argument("--override", action="append", default=[], metavar="SECTION.KEY=VALUE", help="what-if threshold, e.g. detector.alert_for_seconds=10")
    run.set_defaults(func=cmd_run)
    base = sub.add_parser("baseline")
    base.add_argument("--write", default=str(DEFAULT_BASELINE))
    base.set_defaults(func=cmd_baseline)
    comp = sub.add_parser("compare")
    comp.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    comp.add_argument("cases", nargs="*")
    comp.add_argument("--override", action="append", default=[], metavar="SECTION.KEY=VALUE")
    comp.set_defaults(func=cmd_compare)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
