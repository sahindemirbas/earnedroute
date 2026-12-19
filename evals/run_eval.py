"""Run the evaluation tasks under three routing strategies and write a report.

    python evals/run_eval.py --mock
    python evals/run_eval.py --mock --suite hard
    python evals/run_eval.py --roster evals/roster_live.yaml --repeats 3 --max-cost 2.00
    python evals/run_eval.py --roster evals/roster_live.yaml --suite hard --limit 3 --strategies cheapest

Suites: smoke (the default, a pipeline check), hard (meant to separate models)
and all. --strategies picks a subset and --limit N runs only the first N tasks,
so a cheap trial run is possible. The planned call count is printed first.

Mock mode is simulated, needs no keys and writes evals/report.md and
evals/results.json. Live mode uses the enabled routes whose provider has a
key configured and writes evals/report_live.md and evals/results_live.json,
so simulated and real numbers never share a file. Raw model outputs go to
evals/output/ (gitignored). Coding tasks execute model-written code in a
subprocess; that is not a security sandbox.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from earnedroute.evaluation import (
    DEFAULT_SUITE,
    MOCK_NOTICE,
    STRATEGIES,
    SUITES,
    load_suite,
    load_tasks,
    mock_providers,
    planned_calls,
    report_stem,
    run_evaluation,
    summary_table,
    write_report,
)
from earnedroute.providers import build_providers
from earnedroute.roster import load_roster

HERE = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="earnedroute evaluation harness")
    parser.add_argument("--mock", action="store_true", help="simulated run, no API keys")
    parser.add_argument("--roster", default=str(HERE.parent / "config" / "roster.yaml"))
    parser.add_argument(
        "--suite",
        choices=tuple(SUITES),
        default=DEFAULT_SUITE,
        help="smoke (pipeline check, default), hard (meant to separate models) or all",
    )
    parser.add_argument("--tasks", default=None, help="a task folder; overrides --suite")
    parser.add_argument(
        "--strategies", default=",".join(STRATEGIES), help=f"comma separated subset of {','.join(STRATEGIES)}"
    )
    parser.add_argument("--limit", type=int, default=None, help="run only the first N tasks")
    parser.add_argument("--out-dir", default=str(HERE))
    parser.add_argument("--repeats", type=int, default=1, help="runs per task and strategy (3 is suggested live)")
    parser.add_argument("--max-cost", type=float, default=None, help="hard stop in USD; writes a partial report")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    strategies = tuple(s.strip() for s in args.strategies.split(",") if s.strip())
    unknown = [s for s in strategies if s not in STRATEGIES]
    if unknown or not strategies:
        parser.error(f"--strategies: unknown {unknown}; choose from {','.join(STRATEGIES)}")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    roster = load_roster(args.roster)
    tasks = load_tasks(args.tasks) if args.tasks else load_suite(HERE, args.suite)
    if args.limit is not None:
        tasks = tasks[: args.limit]
    if args.mock:
        providers = mock_providers(roster, tasks)
    else:
        providers, skipped = build_providers(roster)
        for name, reason in skipped.items():
            print(f"skipping route {name}: {reason}")
        if not providers:
            print("error: no live route is configured for this roster; use --mock", file=sys.stderr)
            return 2
    calls = planned_calls(tasks, strategies, args.repeats)
    print(
        f"Evaluation ({'mock' if args.mock else 'live'}, suite {args.suite}): {len(tasks)} tasks x "
        f"{len(strategies)} strategies x {args.repeats} repeats = {calls} model calls planned"
    )
    report = run_evaluation(
        roster,
        tasks,
        providers,
        strategies=strategies,
        simulated=args.mock,
        repeats=args.repeats,
        max_cost_usd=args.max_cost,
        output_dir=Path(args.out_dir) / "output",
        suite=args.suite,
    )
    md, js = write_report(report, args.out_dir, report_stem(args.suite, args.mock))
    if args.mock:
        print(MOCK_NOTICE)
    if report.stopped:
        print(f"PARTIAL: {report.stopped} after {len(report.results)} of {calls} calls")
    print(summary_table(report))
    print(f"Wrote {Path(md).name} and {Path(js).name}; raw outputs under output/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
