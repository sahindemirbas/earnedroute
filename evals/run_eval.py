"""Run the evaluation tasks under three routing strategies and write a report.

    python evals/run_eval.py --mock
    python evals/run_eval.py --roster evals/roster_live.yaml --repeats 3 --max-cost 2.00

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
    MOCK_NOTICE,
    STRATEGIES,
    load_tasks,
    mock_providers,
    planned_calls,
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
    parser.add_argument("--tasks", default=str(HERE / "tasks"))
    parser.add_argument("--out-dir", default=str(HERE))
    parser.add_argument("--repeats", type=int, default=1, help="runs per task and strategy (3 is suggested live)")
    parser.add_argument("--max-cost", type=float, default=None, help="hard stop in USD; writes a partial report")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    roster = load_roster(args.roster)
    tasks = load_tasks(args.tasks)
    if args.mock:
        providers = mock_providers(roster, tasks)
    else:
        providers, skipped = build_providers(roster)
        for name, reason in skipped.items():
            print(f"skipping route {name}: {reason}")
        if not providers:
            print("error: no live route is configured for this roster; use --mock", file=sys.stderr)
            return 2
    calls = planned_calls(tasks, STRATEGIES, args.repeats)
    print(f"Evaluation ({'mock' if args.mock else 'live'}): {len(tasks)} tasks x {len(STRATEGIES)} strategies "
          f"x {args.repeats} repeats = {calls} model calls planned")
    report = run_evaluation(roster, tasks, providers, simulated=args.mock, repeats=args.repeats,
                            max_cost_usd=args.max_cost, output_dir=Path(args.out_dir) / "output")
    md, js = write_report(report, args.out_dir, "" if args.mock else "_live")
    if args.mock:
        print(MOCK_NOTICE)
    if report.stopped:
        print(f"PARTIAL: {report.stopped} after {len(report.results)} of {calls} calls")
    print(summary_table(report))
    print(f"Wrote {Path(md).name} and {Path(js).name}; raw outputs under output/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
