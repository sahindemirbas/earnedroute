"""Command line interface: run, models, audit."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from collections.abc import Sequence

from . import __version__
from .approval import PolicyError, approve_all, deny_all, load_policy, make_stdin_approver
from .matrix import MatrixError, ModelMatrix, load_matrix
from .memory import Memory
from .orchestrator import Orchestrator, RunResult
from .planner import JobError, load_job
from .providers import MockProvider, build_provider, configured_live_providers

DEFAULT_MODELS = os.path.join("config", "models.yaml")
DEFAULT_POLICY = os.path.join("config", "policy.yaml")
EXIT_OK, EXIT_USAGE, EXIT_PARTIAL, EXIT_FAILED = 0, 2, 3, 4


def default_db() -> str:
    return os.environ.get("EARNEDROUTE_DB", "earnedroute.db")


def format_run_summary(result: RunResult, mode: str) -> str:
    lines = [f"Run {result.run_id}  job: {result.job_name}  mode: {mode}"]
    if result.simulated:
        lines.append("Note: mock mode, outputs, costs and latencies are simulated, not real model results.")
    status = result.status if not result.stop_reason else f"{result.status} (stopped: {result.stop_reason})"
    lines.append(f"Status: {status}")
    if result.planning is not None:
        plan = result.planning
        lines.append(
            f"Plan: proposed by {plan.model or 'n/a'} ({plan.status}), {len(result.subtasks)} subtasks, "
            f"planning cost {plan.cost_usd:.6f} USD"
        )
    for note in result.notes:
        if not note.startswith("mock mode"):
            lines.append(f"Note: {note}")
    lines.append("")
    header = f"{'Subtask':<12} {'Status':<14} {'Model':<22} {'Reviewer':<30} {'Cost USD':>10}"
    lines.append(header)
    lines.append("-" * len(header))
    for res in result.subtasks:
        if res.reviewer:
            reviewer = f"{res.reviewer} ({res.review_status})"
        elif res.review_status == "no_other_family":
            reviewer = "none: no other family"
        elif res.review_status in ("not_reviewed", "disabled", "not_applicable"):
            reviewer = "n/a"
        else:
            reviewer = res.review_status
        lines.append(
            f"{res.subtask_id:<12} {res.status:<14} {res.model or 'n/a':<22} {reviewer:<30} "
            f"{res.cost_usd:>10.6f}"
        )
    details = [r for r in result.subtasks if r.error or r.review_status in ("no_other_family", "failed")]
    if details:
        lines.append("")
        for res in details:
            text = res.error or res.review_notes
            lines.append(f"  {res.subtask_id}: {text}")
    lines.append("")
    lines.append(
        f"Spent: {result.spent_usd:.6f} USD of {result.budget_usd:.6f} USD budget, "
        f"budget left: {result.remaining_usd:.6f} USD"
    )
    lines.append(f"Model calls: {result.iterations} (cap {result.max_iterations})")
    lines.append(f"Run id: {result.run_id}")
    lines.append(f"Audit trail: earnedroute audit {result.run_id}")
    return "\n".join(lines)


def _cmd_run(args: argparse.Namespace) -> int:
    matrix = load_matrix(args.models)
    policy = load_policy(args.policy)
    job = load_job(args.job)
    if args.mock:
        providers = {"mock": MockProvider()}
        mode = "mock"
    else:
        names = configured_live_providers() & {m.provider for m in matrix.models if m.enabled}
        if not names:
            print("error: no live provider is configured (set an API key) or use --mock",
                  file=sys.stderr)
            return EXIT_USAGE
        providers = {name: build_provider(name) for name in sorted(names)}
        mode = "live"
    if args.yes:
        approval = approve_all
    elif args.no_approve or not sys.stdin.isatty():
        approval = deny_all
    else:
        approval = make_stdin_approver()
    with Memory(args.db) as memory:
        orch = Orchestrator(matrix, providers, memory=memory, policy=policy, approval=approval)
        result = orch.run(job, budget_usd=args.budget, max_iterations=args.max_iterations, run_id=args.run_id)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(format_run_summary(result, mode))
    return {"completed": EXIT_OK, "partial": EXIT_PARTIAL}.get(result.status, EXIT_FAILED)


def format_models(matrix: ModelMatrix) -> str:
    caps = list(matrix.capabilities)
    header = f"{'Model':<22} {'Provider':<10} {'Family':<12} {'In/Mtok':>8} {'Out/Mtok':>9}  " + " ".join(
        f"{c[:10]:>10}" for c in caps
    ) + "  Notes"
    lines = [header, "-" * len(header)]
    for m in matrix.models:
        notes = []
        if not m.enabled:
            notes.append("disabled")
        if not m.price_verified:
            notes.append("price unverified")
        scores = " ".join(f"{m.score(c):>10.2f}" for c in caps)
        lines.append(
            f"{m.name:<22} {m.provider:<10} {m.family:<12} {m.input_cost_per_mtok:>8.2f} "
            f"{m.output_cost_per_mtok:>9.2f}  {scores}  {', '.join(notes)}"
        )
    lines.append("")
    lines.append("Scores are example priors, not measured results. Prices are USD per million tokens.")
    return "\n".join(lines)


def _cmd_models(args: argparse.Namespace) -> int:
    print(format_models(load_matrix(args.models)))
    return EXIT_OK


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return json.dumps(value)


def _cmd_audit(args: argparse.Namespace) -> int:
    with Memory(args.db) as memory:
        run = memory.get_run(args.run_id)
        if run is None:
            print(f"error: run '{args.run_id}' not found in {args.db}", file=sys.stderr)
            return EXIT_USAGE
        entries = memory.get_audit(args.run_id)
    if args.json:
        print(json.dumps([e.__dict__ for e in entries], indent=2))
        return EXIT_OK
    print(f"Audit trail for run {run['run_id']} (job: {run['job_name']}, mode: {run['mode']}, "
          f"status: {run['status']})")
    for e in entries:
        ts = dt.datetime.fromtimestamp(e.ts, tz=dt.timezone.utc).strftime("%H:%M:%S")
        data = " ".join(
            f"{k}={_fmt(v)}" for k, v in e.data.items() if v is not None and v != "" and v != []
        )
        print(f"{e.seq:>4} {ts} {e.event:<22} {e.subtask_id or 'n/a':<10} {data}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="earnedroute", description=__doc__)
    parser.add_argument("--version", action="version", version=f"earnedroute {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a job file")
    run.add_argument("job", help="path to a job YAML file")
    run.add_argument("--mock", action="store_true", help="use the deterministic mock provider only")
    run.add_argument("--budget", type=float, help="run budget in USD (overrides the job file)")
    run.add_argument("--max-iterations", type=int, help="cap on model calls for the run")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="approve every action that needs approval")
    group.add_argument("--no-approve", action="store_true", help="deny every action that needs approval")
    run.add_argument("--models", default=DEFAULT_MODELS, help="model matrix YAML")
    run.add_argument("--policy", default=DEFAULT_POLICY, help="action policy YAML")
    run.add_argument("--db", default=default_db(), help="SQLite file for memory and audit log")
    run.add_argument("--json", action="store_true", help="print the result as JSON")
    run.add_argument("--run-id", help="use this run id instead of a random one")
    run.set_defaults(func=_cmd_run)

    models = sub.add_parser("models", help="show the model matrix")
    models.add_argument("--models", default=DEFAULT_MODELS)
    models.set_defaults(func=_cmd_models)

    audit = sub.add_parser("audit", help="print the audit trail of a run")
    audit.add_argument("run_id")
    audit.add_argument("--db", default=default_db())
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=_cmd_audit)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (MatrixError, JobError, PolicyError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
