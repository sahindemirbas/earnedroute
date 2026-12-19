"""CLI commands `earnedroute receipts` and `earnedroute resume` (docs/receipts-and-resume.md)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .approval import load_policy
from .config import find_config
from .memory import Memory
from .orchestrator import Orchestrator
from .providers import build_providers
from .receipts import STALE, TAMPERED, ReceiptStore
from .resume import ResumeRefused, RunStateStore
from .roster import load_roster

EXIT_OK, EXIT_USAGE, EXIT_PARTIAL, EXIT_FAILED = 0, 2, 3, 4  # as in cli.py


def _cmd_receipts(args: argparse.Namespace) -> int:
    if not Path(args.db).exists():
        print(f"error: database {args.db} not found", file=sys.stderr)
        return EXIT_USAGE
    with Memory(args.db) as memory:
        if memory.get_run(args.run_id) is None:
            print(f"error: run {args.run_id} not found in {args.db}", file=sys.stderr)
            return EXIT_USAGE
        store = ReceiptStore(memory)
        if not args.verify:
            rows = [
                r.summary()
                | {
                    "subtask_id": r.subtask_id,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "output_digest": r.output_digest,
                }
                for r in store.for_run(args.run_id)
            ]
            if args.json:
                print(json.dumps(rows, indent=2))
                return EXIT_OK
            if not rows:
                print(f"Run {args.run_id}: no check receipts")
                return EXIT_OK
            print(f"Run {args.run_id}: {len(rows)} check receipt(s)")
            for r in rows:
                code = "-" if r["exit_code"] is None else r["exit_code"]
                print(
                    f"  {r['seq']:>3}  {r['subtask_id']}  {r['kind']}  {r['state']}  exit {code}  "
                    f"{r['route'] or '-'}  tree {str(r['tree_hash'])[:12]}  $ {r['command']}"
                )
                if r["reason"]:
                    print(f"       reason: {r['reason']}")
            return EXIT_OK
        workspace = args.workspace
        if workspace is None:
            state = RunStateStore(memory.conn).load(args.run_id)
            workspace = state.workspace if state is not None else None
        report = store.verify(args.run_id, workspace)
    if args.json:
        print(json.dumps({"run_id": args.run_id, "workspace": workspace, "receipts": report}, indent=2))
    else:
        where = f"against {workspace}" if workspace and Path(workspace).is_dir() else "(tree not checked)"
        print(f"Run {args.run_id}: verifying {len(report)} receipt(s) {where}")
        for r in report:
            print(f"  {r['seq']:>3}  {r['status']:<8} {r['subtask_id']}  {r['state']}  $ {r['command']}")
            print(f"       {r['reason']}")
    statuses = {r["status"] for r in report}
    return EXIT_FAILED if TAMPERED in statuses else EXIT_PARTIAL if STALE in statuses else EXIT_OK


def _cmd_resume(args: argparse.Namespace) -> int:
    from .cli import _approval_for, format_run_summary, print_run_event, run_exit_code

    roster = load_roster(find_config("roster", args.roster))
    policy = load_policy(find_config("policy", args.policy))
    providers, skipped = build_providers(roster, mock=args.mock)
    mode = "mock" if args.mock else "live"
    if not providers:
        hint = "; ".join(f"{k}: {v}" for k, v in skipped.items()) or "no enabled routes"
        print(f"error: no route can run in {mode} mode ({hint})", file=sys.stderr)
        return EXIT_USAGE
    with Memory(args.db) as memory:
        orch = Orchestrator(
            roster,
            providers,
            memory=memory,
            policy=policy,
            approval=_approval_for(args),
            on_event=None if args.json else print_run_event,
        )
        try:
            result = orch.resume(
                args.run_id,
                budget_usd=args.budget,
                max_iterations=args.max_iterations,
                allow_config_change=args.allow_config_change,
                accept_workspace_changes=args.accept_workspace_changes,
            )
        except (ResumeRefused, ValueError) as exc:
            print(f"error: cannot resume run {args.run_id}: {exc}", file=sys.stderr)
            return EXIT_USAGE
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(format_run_summary(result, mode))
    return run_exit_code(result)


def add_parsers(sub: argparse._SubParsersAction, default_db: str) -> None:
    receipts = sub.add_parser("receipts", help="list or verify the check receipts of a run")
    receipts.add_argument("run_id")
    receipts.add_argument(
        "--verify",
        action="store_true",
        help="recompute the chain, the HMACs and the tree hash: valid, stale or tampered",
    )
    receipts.add_argument("--workspace", help="folder to compare tree hashes against (default: the run's working copy)")
    receipts.add_argument("--db", default=default_db)
    receipts.add_argument("--json", action="store_true")
    receipts.set_defaults(func=_cmd_receipts)

    resume = sub.add_parser("resume", help="continue a run that stopped (budget, crash, interrupt, denial)")
    resume.add_argument("run_id")
    resume.add_argument("--budget", type=float, help="extra USD on top of what the run had left")
    resume.add_argument("--max-iterations", type=int, help="extra model calls on top of the run's cap")
    resume.add_argument(
        "--allow-config-change",
        action="store_true",
        help="continue even if the roster or policy changed since the run started",
    )
    resume.add_argument(
        "--accept-workspace-changes",
        action="store_true",
        help="continue even if files in the working copy changed since the run stopped",
    )
    resume.add_argument("--mock", action="store_true", help="use the deterministic mock provider only")
    group = resume.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="approve every action that needs approval")
    group.add_argument("--no-approve", action="store_true", help="deny every action that needs approval")
    resume.add_argument("--roster", help="role roster YAML (must match the run unless --allow-config-change)")
    resume.add_argument("--policy", help="action policy YAML (must match the run unless --allow-config-change)")
    resume.add_argument("--db", default=default_db, help="SQLite file the run was recorded in")
    resume.add_argument("--json", action="store_true", help="print the result as JSON")
    resume.set_defaults(func=_cmd_resume)
