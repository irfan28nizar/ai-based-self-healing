"""Command line: ``python -m simulator {list,run,baseline,compare}``."""
from __future__ import annotations

import argparse
import dataclasses
import sys
import tomllib
from pathlib import Path
from typing import Any

from simulator import BANNER
from simulator.loader import SCENARIO_DIR, load_all
from simulator.report import build_report, build_summary, compare, dumps, to_markdown
from simulator.runner import run_and_check

DEFAULT_BASELINE = Path(__file__).parent / "baselines" / "v1"
DEFAULT_OUT = Path(__file__).parent / "out"
SECTIONS = {"detector", "analyzer", "controller"}


def parse_sets(pairs: list[str]) -> dict[str, dict[str, Any]]:
    """``--set detector.alert_for_seconds=10`` -> {"detector": {"alert_for_seconds": 10}}."""
    result: dict[str, dict[str, Any]] = {}
    for pair in pairs:
        if "=" not in pair or "." not in pair.split("=", 1)[0]:
            raise SystemExit(f"--set expects section.key=value, got {pair!r}")
        target, raw = pair.split("=", 1)
        section, key = target.split(".", 1)
        if section not in SECTIONS:
            raise SystemExit(f"--set section must be one of {sorted(SECTIONS)}, got {section!r}")
        try:
            value = tomllib.loads(f"v = {raw}")["v"]
        except tomllib.TOMLDecodeError:
            value = raw
        result.setdefault(section, {})[key] = value
    return result


def apply_sets(scenario, sets: dict[str, dict[str, Any]]):
    changes = {s: {**getattr(scenario, s), **values} for s, values in sets.items()}
    return dataclasses.replace(scenario, **changes)


def select(scenarios, names: list[str]):
    if not names:
        return scenarios
    by_name = {s.name: s for s in scenarios}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise SystemExit(f"unknown scenario(s): {missing}; try `python -m simulator list`")
    return [by_name[n] for n in names]


def run_all(names: list[str], sets: dict[str, dict[str, Any]], scenario_dir=SCENARIO_DIR) -> list[dict[str, Any]]:
    reports = []
    for scenario in select(load_all(scenario_dir), names):
        scenario = apply_sets(scenario, sets)
        reports.append(build_report(run_and_check(scenario), scenario))
    return reports


def cmd_list(args) -> int:
    for s in load_all():
        marker = f"  [known failure {s.known_failure}]" if s.known_failure else ""
        print(f"{s.name}{marker}")
    return 0


def cmd_run(args) -> int:
    print(BANNER)
    reports = run_all(args.scenarios, parse_sets(args.set))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    bad = 0
    for report in reports:
        (out / f"{report['scenario']}.json").write_text(dumps(report))
        (out / f"{report['scenario']}.md").write_text(to_markdown(report))
        print(f"{report['scenario']:42s} {report['outcome']:16s} detection={report['metrics']['detection_delay_seconds']} assessment={report['metrics']['assessment']}")
        bad += report["outcome"] in ("fail", "unexpected_pass")
    print(f"wrote {len(reports)} reports to {out}")
    return 1 if bad else 0


def cmd_baseline(args) -> int:
    print(BANNER)
    directory = Path(args.write)
    directory.mkdir(parents=True, exist_ok=True)
    reports = run_all(args.scenarios, parse_sets(args.set))
    for report in reports:
        (directory / f"{report['scenario']}.json").write_text(dumps(build_summary(report)))
    print(f"wrote {len(reports)} baseline summaries to {directory}")
    return 0


def cmd_compare(args) -> int:
    import json

    print(BANNER)
    directory = Path(args.baseline)
    diffs: list[str] = []
    for report in run_all(args.scenarios, parse_sets(args.set)):
        path = directory / f"{report['scenario']}.json"
        stored = json.loads(path.read_text()) if path.exists() else None
        diffs += compare(stored, build_summary(report))
    if not diffs:
        print("no differences from baseline")
        return 0
    print("\n".join(diffs))
    print(f"{len(diffs)} difference(s) from baseline")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m simulator", description=BANNER)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list").set_defaults(func=cmd_list)

    def common(p):
        p.add_argument("scenarios", nargs="*", help="scenario names (default: all)")
        p.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE", help="override a threshold, e.g. detector.alert_for_seconds=10")

    run = sub.add_parser("run")
    common(run)
    run.add_argument("--out", default=str(DEFAULT_OUT))
    run.set_defaults(func=cmd_run)
    base = sub.add_parser("baseline")
    common(base)
    base.add_argument("--write", default=str(DEFAULT_BASELINE))
    base.set_defaults(func=cmd_baseline)
    comp = sub.add_parser("compare")
    common(comp)
    comp.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    comp.set_defaults(func=cmd_compare)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
