"""Run the fixed sample of public benchmark exercises in agent mode under four strategies.

    python evals/public/run_public.py --mock
    python evals/public/fetch_benchmark.py
    python evals/public/run_public.py --roster evals/roster_live.yaml --repeats 1 --max-cost 5.00
    python evals/public/run_public.py --roster evals/roster_live.yaml --strategies cheap_first --max-cost 7.00
    python evals/public/run_public.py --mock --hidden-tests

Mock mode needs no network, no keys and no download: it runs scripted mock agents on three
synthetic fixture exercises and proves only that the pipeline works. Live mode runs the task ids
in task_ids.txt from the fetched cache on the roster's enabled routes and costs money.

--hidden-tests keeps each exercise's test file out of the worker's workspace: only the reviewer's
throwaway copy gets it (a reviewer-only file of the subtask) and runs it as the done criterion. The
single-model strategies then work without the tests and without a reviewer. Grading is the same in
both modes. The default output folder gets a -hidden suffix.

Results are appended to OUT_DIR/results.jsonl, one line per finished task, strategy and repeat;
a rerun skips what is already there (--fresh starts over). A later session can add a strategy with
--strategies; the report then covers every strategy in the results file. --max-cost counts the cost
of all runs in the file, earlier sessions included. The report goes to OUT_DIR/report.md
and OUT_DIR/report.json. Model-written code runs in a subprocess with a timeout: that is not a
security sandbox.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from bench import (  # noqa: E402
    CACHE_DIR,
    EXERCISES_SUBDIR,
    FIXTURE_ROOT,
    MOCK_BANNER,
    PUBLIC_STRATEGIES,
    TASK_LIST_FILE,
    BenchRun,
    list_exercises,
    load_pin,
    load_results,
    read_task_list,
    review_table,
    run_benchmark,
    summary_table,
    write_report,
)
from mock_agents import scenarios_for  # noqa: E402

from earnedroute.approval import load_policy  # noqa: E402
from earnedroute.providers import build_providers  # noqa: E402
from earnedroute.providers.mock import MockProvider  # noqa: E402
from earnedroute.roster import load_roster  # noqa: E402


def default_out_dir(mock: bool, hidden_tests: bool) -> Path:
    return HERE / "output" / (("mock" if mock else "live") + ("-hidden" if hidden_tests else ""))


def report_only(args: argparse.Namespace, strategies: tuple[str, ...], pin: dict, roster) -> int:
    """Rebuild the report from a results file. No provider is built and no model is called."""
    if args.mock:
        task_ids = list_exercises(Path(args.exercises) if args.exercises else FIXTURE_ROOT / EXERCISES_SUBDIR)
    else:
        task_ids = read_task_list(args.task_list)
    if args.limit is not None:
        task_ids = task_ids[: args.limit]
    out_dir = Path(args.out_dir) if args.out_dir else default_out_dir(args.mock, args.hidden_tests)
    results_path = out_dir / "results.jsonl"
    if not results_path.exists():
        print(f"error: {results_path} not found", file=sys.stderr)
        return 2
    results = load_results(results_path)
    run = BenchRun(results, task_ids, strategies, max((r.repeat for r in results), default=1))
    source = " (mock: synthetic fixture exercises, not the benchmark)" if args.mock else ""
    md, js = write_report(
        run,
        out_dir,
        simulated=args.mock,
        pin=pin,
        roster=roster,
        source=source,
        date=args.date,
        hidden_tests=args.hidden_tests,
    )
    print(f"Wrote {md} and {js} from {len(results)} results (no model calls)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="public benchmark harness (agent mode)")
    parser.add_argument("--mock", action="store_true", help="scripted mock agents on the synthetic fixtures")
    parser.add_argument("--roster", default=str(ROOT / "config" / "roster.yaml"))
    parser.add_argument("--policy", default=str(ROOT / "config" / "policy.yaml"))
    parser.add_argument("--exercises", default=None, help="practice folder; default: fixtures (mock) or the cache")
    parser.add_argument("--task-list", default=str(TASK_LIST_FILE))
    parser.add_argument(
        "--strategies",
        default=",".join(PUBLIC_STRATEGIES),
        help=f"comma separated subset of {','.join(PUBLIC_STRATEGIES)}",
    )
    parser.add_argument("--limit", type=int, default=None, help="run only the first N tasks")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--max-cost", type=float, default=None, help="hard stop in USD; writes a partial report")
    parser.add_argument("--task-budget", type=float, default=0.50, help="budget per run in USD")
    parser.add_argument("--grade-timeout", type=float, default=120.0, help="seconds for the grading test run")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="default: evals/public/output/mock or .../live (mock-hidden or live-hidden with --hidden-tests)",
    )
    parser.add_argument(
        "--hidden-tests",
        action="store_true",
        help="keep the exercise's test file out of the worker's workspace; only the reviewer's "
        "throwaway copy gets it and runs it as the done criterion",
    )
    parser.add_argument("--fresh", action="store_true", help="delete earlier results instead of resuming")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="rewrite report.md and report.json from OUT_DIR/results.jsonl; makes no model calls",
    )
    parser.add_argument("--date", default=None, help="date shown in the report (default: today, UTC)")
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    strategies = tuple(s.strip() for s in args.strategies.split(",") if s.strip())
    unknown = [s for s in strategies if s not in PUBLIC_STRATEGIES]
    if unknown or not strategies:
        parser.error(f"--strategies: unknown {unknown}; choose from {','.join(PUBLIC_STRATEGIES)}")

    # Commands the agents run (python3 -m pytest) use the interpreter running this script.
    os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
    pin = load_pin()
    roster = load_roster(args.roster)
    policy = load_policy(args.policy)
    if args.report_only:
        return report_only(args, strategies, pin, roster)
    if args.mock:
        practice = Path(args.exercises) if args.exercises else FIXTURE_ROOT / EXERCISES_SUBDIR
        task_ids = list_exercises(practice)

        def providers_for(task_id: str) -> dict:
            return {"mock": MockProvider(scenarios_for(task_id, hidden_tests=args.hidden_tests))}

        source = " (mock: synthetic fixture exercises, not the benchmark)"
    else:
        practice = Path(args.exercises) if args.exercises else CACHE_DIR / f"polyglot-{pin['sha']}" / EXERCISES_SUBDIR
        if not practice.is_dir():
            print(f"error: {practice} not found; run python evals/public/fetch_benchmark.py first", file=sys.stderr)
            return 2
        task_ids = read_task_list(args.task_list)
        providers, skipped = build_providers(roster)
        for name, reason in skipped.items():
            print(f"skipping route {name}: {reason}")
        if not providers:
            print("error: no live route is configured for this roster; use --mock", file=sys.stderr)
            return 2

        def providers_for(task_id: str) -> dict:
            return providers

        source = ""
    if args.limit is not None:
        task_ids = task_ids[: args.limit]
    out_dir = Path(args.out_dir) if args.out_dir else default_out_dir(args.mock, args.hidden_tests)
    results_path = out_dir / "results.jsonl"
    if args.fresh and results_path.exists():
        results_path.unlink()
    runs = len(task_ids) * len(strategies) * args.repeats
    steps = policy.agent.max_steps
    mode = ", hidden acceptance tests" if args.hidden_tests else ""
    print(
        f"Public benchmark ({'mock' if args.mock else 'live'}{mode}): {len(task_ids)} tasks x {len(strategies)} "
        f"strategies x {args.repeats} repeats = {runs} runs. Each single-model run makes up to {steps} agent "
        f"calls; a by_role run up to about {6 * steps} (worker, revision, escalation and their reviews); a "
        f"cheap_first run about {4 * steps} per route it climbs (worker, revision and their reviews)."
    )
    run = run_benchmark(
        task_ids,
        practice,
        roster,
        providers_for,
        policy,
        results_path=results_path,
        work_dir=out_dir / "work",
        strategies=strategies,
        repeats=args.repeats,
        max_cost_usd=args.max_cost,
        task_budget_usd=args.task_budget,
        grade_timeout_s=args.grade_timeout,
        hidden_tests=args.hidden_tests,
        progress=print,
    )
    md, js = write_report(
        run, out_dir, simulated=args.mock, pin=pin, roster=roster, source=source, hidden_tests=args.hidden_tests
    )
    if args.mock:
        print(MOCK_BANNER)
    if run.skipped:
        print(f"resumed: {run.skipped} runs were already in {results_path.name} and were not repeated")
    if run.stopped:
        print(f"PARTIAL: {run.stopped}")
    print(summary_table(run))
    print(review_table(run))
    print(f"Wrote {md} and {js}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
