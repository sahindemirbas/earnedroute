"""Run the evaluation task set under three strategies and write a report.

    python evals/run_eval.py --mock      # simulated, no keys, deterministic
    python evals/run_eval.py             # live: uses enabled models whose provider is configured

Mock mode writes evals/report.md and evals/results.json. Live mode writes
evals/report_live.md and evals/results_live.json so simulated and real
numbers are never mixed in one file.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from earnedroute.evaluation import (
    MOCK_NOTICE,
    load_tasks,
    mock_providers,
    run_evaluation,
    summary_table,
    write_report,
)
from earnedroute.matrix import load_matrix
from earnedroute.providers import build_provider, configured_live_providers

HERE = Path(__file__).resolve().parent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="earnedroute evaluation harness")
    parser.add_argument("--mock", action="store_true", help="simulated run, no API keys")
    parser.add_argument("--models", default=str(HERE.parent / "config" / "models.yaml"))
    parser.add_argument("--tasks", default=str(HERE / "tasks"))
    parser.add_argument("--out-dir", default=str(HERE))
    args = parser.parse_args(argv)

    matrix = load_matrix(args.models)
    tasks = load_tasks(args.tasks)
    if args.mock:
        providers = mock_providers(matrix, tasks)
    else:
        names = configured_live_providers() & {m.provider for m in matrix.models if m.enabled}
        if not names:
            print("error: no live provider is configured; use --mock", file=sys.stderr)
            return 2
        providers = {name: build_provider(name) for name in sorted(names)}
    report = run_evaluation(matrix, tasks, providers, simulated=args.mock)
    md, js = write_report(report, args.out_dir, "" if args.mock else "_live")
    print(f"Evaluation ({report.mode}), {len(tasks)} tasks")
    if args.mock:
        print("SIMULATED: " + MOCK_NOTICE)
    print(summary_table(report))
    print(f"Wrote {Path(md).name} and {Path(js).name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
