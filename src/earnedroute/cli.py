"""Command line interface: run, agent, roster, ledger, smoke, init, audit, serve."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from . import __version__
from .agent import AgentResult, AgentRunner, Brief
from .approval import ApprovalGate, PolicyError, approve_all, deny_all, load_policy, make_stdin_approver
from .budget import BudgetBreaker
from .config import find_config
from .ledger import Ledger, format_ledger
from .memory import Memory
from .orchestrator import Orchestrator, RunResult
from .planner import JobError, load_job
from .providers import build_providers
from .providers.base import AuthError, CompletionRequest, ProviderError, ProviderTimeout, RateLimitError
from .roster import Roster, RosterError, check_roster, load_roster
from .scaffold import WORKSPACE_COMMAND, init_project
from .tools import Workspace, build_toolset

EXIT_OK, EXIT_USAGE, EXIT_PARTIAL, EXIT_FAILED = 0, 2, 3, 4
EXIT_INTERRUPTED = 130  # Ctrl-C, as a shell reports SIGINT


def default_db() -> str:
    return os.environ.get("EARNEDROUTE_DB", "earnedroute.db")


_PLAIN_ASSIGNMENT = ("roster_default", "declared", "orchestrator", "roster_orchestrator", "tool", None)


def format_subtask_extras(result: RunResult) -> list[str]:
    """Learned routing, risk, security, checks and lessons per subtask, only where they say something."""
    lines = []
    for res in result.subtasks:
        parts = []
        if res.assigned_by not in _PLAIN_ASSIGNMENT and res.difficulty:
            parts.append(f"difficulty {res.difficulty}")
        if res.probe:
            parts.append(f"probe {res.probe}")
        if res.risk and (res.risk_source != "default" or res.review_depth != "review"):
            parts.append(f"risk {res.risk} ({res.risk_source}), review {res.review_depth}")
        if res.security:
            parts.append(
                f"security review {res.security_status}"
                + (f" by {res.security_reviewer}" if res.security_reviewer else "")
            )
        if res.status == "conflict":
            parts.append("merge conflict, changes not applied")
        if res.checks:
            counts: dict[str, int] = {}
            for check in res.checks:
                counts[check["state"]] = counts.get(check["state"], 0) + 1
            parts.append("checks " + ", ".join(f"{n} {state}" for state, n in sorted(counts.items())))
        if res.lessons:
            parts.append("lessons " + ", ".join(str(i) for i in res.lessons))
        if parts:
            lines.append(f"  {res.subtask_id}: " + "; ".join(parts))
    return lines


def format_run_summary(result: RunResult, mode: str) -> str:
    lines = [f"Run {result.run_id}  job: {result.job_name}  mode: {mode}"]
    if result.simulated:
        lines.append("Note: mock mode, outputs, costs and latencies are simulated, not real model results.")
    status = result.status if not result.stop_reason else f"{result.status} (stopped: {result.stop_reason})"
    lines.append(f"Status: {status}")
    if result.resumed:
        lines.append("Resumed: yes, finished subtasks were reloaded, not run again")
    if result.evidence:
        lines.append(f"Evidence: {result.evidence} (earnedroute receipts {result.run_id} --verify)")
    for check in result.plan_verification:
        by = f" by {check['verifier']}" if check.get("verifier") else ""
        lines.append(
            f"Plan verification{by}: {check.get('status')}" + (f", {check['reason']}" if check.get("reason") else "")
        )
    if result.planning is not None:
        plan = result.planning
        lines.append(
            f"Plan: assigned by orchestrator {plan.route or 'n/a'} ({plan.status}), {len(result.subtasks)} "
            f"subtasks, planning cost {plan.cost_usd:.6f} USD"
        )
    for note in result.notes:
        if not note.startswith("mock mode"):
            lines.append(f"Note: {note}")
    lines.append("")
    header = (
        f"{'Subtask':<12} {'Type':<11} {'Status':<14} {'Route':<20} {'Reviewer':<26} {'Grade':<10} {'Cost USD':>10}"
    )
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
        grade = "/".join(res.grades[r] for r in res.grades) or "n/a"
        lines.append(
            f"{res.subtask_id:<12} {res.task_type:<11} {res.status:<14} {res.route or 'n/a':<20} {reviewer:<26} "
            f"{grade:<10} {res.cost_usd:>10.6f}"
        )
    lines.append("")
    lines.append("Assignments:")
    for res in result.subtasks:
        if res.assigned_by and res.assigned_by != "tool":
            esc = f" (escalated from {res.escalated_from})" if res.escalated_from else ""
            lines.append(f"  {res.subtask_id}: {res.route}{esc}, by {res.assigned_by}: {res.reason}")
    flagged = (
        "no_other_family",
        "failed",
        "reviewer_truncated",
        "unparseable_verdict",
        "reviewer_step_limit",
        "reviewer_failed",
        "no_receipt",
    )
    details = [r for r in result.subtasks if r.error or r.review_status in flagged]
    for res in details:
        lines.append(f"  {res.subtask_id}: {res.error or res.review_notes}")
    lines.extend(format_subtask_extras(result))
    for item in result.demoted:
        lines.append(f"  demoted by the ledger rule during this run: {item}")
    for item in result.probes:
        lines.append(f"  probe assignment (graded like any outcome): {item}")
    if result.workspace is not None:
        lines.append("")
        lines.extend(format_workspace_summary(result))
    lines.append("")
    lines.append(
        f"Spent: {result.spent_usd:.6f} USD of {result.budget_usd:.6f} USD budget, "
        f"budget left: {result.remaining_usd:.6f} USD"
    )
    lines.append(f"Model calls: {result.iterations} (cap {result.max_iterations})")
    lines.append(f"Run id: {result.run_id}")
    lines.append(f"Audit trail: earnedroute audit {result.run_id}")
    return "\n".join(lines)


def format_workspace_summary(result: RunResult) -> list[str]:
    """Files changed and where they are, for a workspace run."""
    lines = [f"Files changed ({len(result.changes)}):"]
    lines += [f"  {line}" for line in result.changes] or ["  none"]
    if result.in_place:
        lines.append(f"Worked in place: {result.workspace} (your files were changed directly)")
    else:
        lines.append(f"Working copy: {result.workspace}")
        lines.append(
            f"Your folder {result.workspace_source} was not changed. Review the copy, then copy back "
            "what you want to keep (or run again with --in-place)."
        )
    return lines


def _short_args(name: str, arguments: dict) -> str:
    if name == "run_command":
        return str(arguments.get("command", ""))
    if "path" in arguments:
        extra = f" {_one_line(arguments.get('pattern', ''), 40)}" if "pattern" in arguments else ""
        return f"{arguments['path']}{extra}"
    return _one_line(json.dumps(arguments), 60)


def print_run_event(kind: str, data: dict) -> None:
    """Live progress lines for workspace runs, one line per tool call."""
    sid = data.get("subtask_id", "")
    if kind == "planned":
        print(
            f"plan  {sid}: {data.get('task_type')} on {data.get('route')} ({data.get('mode')}): "
            f"{_one_line(data.get('goal', ''), 90)}"
        )
        for criterion in data.get("done_criteria") or []:
            print(f"        done when: {_one_line(criterion, 100)}")
    elif kind == "subtask_started":
        print(f"\n[{sid}] {data.get('task_type')} on {data.get('route')}, {data.get('mode')} mode")
        print(f"  goal: {_one_line(data.get('goal', ''), 110)}")
    elif kind == "tool":
        status = "ok" if data.get("ok") else "error"
        print(
            f"  {data.get('role'):<8} {data.get('step'):>2} {data.get('name'):<15} "
            f"{_one_line(_short_args(str(data.get('name')), data.get('arguments') or {}), 50)}  "
            f"[{status}] {_one_line(data.get('result', ''), 60)}"
        )
    elif kind == "worker_report":
        print(f"  report from {data.get('route')}: {_one_line(data.get('report', ''), 100)}")
    elif kind == "verdict":
        print(f"  verdict from {data.get('reviewer')}: {data.get('status')}")
        for c in data.get("criteria") or []:
            print(f"    [{'met' if c.get('met') else 'not met'}] {_one_line(c.get('criterion', ''), 60)}")
            print(f"      evidence: {_one_line(c.get('evidence', ''), 100)}")
        for finding in data.get("findings") or []:
            print(f"    finding: {_one_line(finding, 100)}")
    elif kind == "revision":
        print(f"  revision {data.get('revision')} on {data.get('route')} with the reviewer's findings")
    elif kind == "escalated":
        print(f"  escalated from {data.get('from_route')} to {data.get('to_route')}")


def _cmd_run(args: argparse.Namespace) -> int:
    roster = load_roster(find_config("roster", args.roster))
    policy = load_policy(find_config("policy", args.policy))
    job = load_job(args.job)
    providers, skipped = build_providers(roster, mock=args.mock)
    mode = "mock" if args.mock else "live"
    if not providers:
        hint = "; ".join(f"{k}: {v}" for k, v in skipped.items()) or "no enabled routes"
        print(f"error: no route can run in {mode} mode ({hint})", file=sys.stderr)
        return EXIT_USAGE
    approval = _approval_for(args)
    with Memory(args.db) as memory:
        orch = Orchestrator(
            roster,
            providers,
            memory=memory,
            policy=policy,
            approval=approval,
            runs_dir=args.runs_dir,
            on_event=None if args.json else print_run_event,
        )
        workspace = args.workspace or job.workspace
        if workspace is not None and not args.json:
            where = (
                "in place: agents will change the files in this folder"
                if args.in_place
                else f"on a working copy under {args.runs_dir}/; your folder is not changed"
            )
            print(f"Workspace job: {workspace}, running {where}")
        result = orch.run(
            job,
            budget_usd=args.budget,
            max_iterations=args.max_iterations,
            run_id=args.run_id,
            workspace=args.workspace,
            in_place=args.in_place,
        )
        if workspace is not None and not args.json:
            print()
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(format_run_summary(result, mode))
    return run_exit_code(result)


def run_exit_code(result: RunResult) -> int:
    if result.stop_reason == "interrupted":
        return EXIT_INTERRUPTED
    return {"completed": EXIT_OK, "partial": EXIT_PARTIAL}.get(result.status, EXIT_FAILED)


def _approval_for(args: argparse.Namespace):
    if args.yes:
        return approve_all
    if args.no_approve or not sys.stdin.isatty():
        return deny_all
    return make_stdin_approver()


def _one_line(value: object, limit: int = 120) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _print_agent_event(kind: str, data: dict) -> None:
    if kind == "thought":
        print(f"  model: {_one_line(data['text'])}")
    elif kind == "tool_call":
        print(f"[{data['step']}] {data['name']} {_one_line(json.dumps(data['arguments']))}")
    elif kind == "tool_result":
        first = data["text"].strip().splitlines()[0] if data["text"].strip() else ""
        print(f"    {'ok' if data['ok'] else 'failed'}: {_one_line(first)}")
    sys.stdout.flush()


def format_agent_summary(result: AgentResult, run_id: str, mode: str, budget_usd: float) -> str:
    lines = [""]
    if result.simulated:
        lines.append("Note: mock mode, the agent turns, costs and latencies are simulated.")
    changed = result.files_changed
    lines += [
        f"Status: {result.status}",
        f"Route: {result.route or 'n/a'}  mode: {mode}",
        f"Steps: {result.steps}, model calls: {result.model_calls}, tool calls: {len(result.tool_calls)}",
        f"Files added: {', '.join(changed.added) or 'none'}",
        f"Files modified: {', '.join(changed.modified) or 'none'}",
        f"Files deleted: {', '.join(changed.deleted) or 'none'}",
        f"Spent: {result.cost_usd:.6f} USD of {budget_usd:.6f} USD budget "
        f"({result.input_tokens} input, {result.output_tokens} output tokens)",
    ]
    if result.error:
        lines.append(f"Stopped: {result.error}")
    lines += ["", "Report:", result.report.strip() or "(no report)", "", f"Audit trail: earnedroute audit {run_id}"]
    return "\n".join(lines)


def _cmd_agent(args: argparse.Namespace) -> int:
    roster = load_roster(find_config("roster", args.roster))
    policy = load_policy(find_config("policy", args.policy))
    route = roster.get(args.route)
    mode = "mock" if args.mock else "live"
    if not Path(args.workspace).is_dir():
        print(f"error: workspace '{args.workspace}' is not a folder", file=sys.stderr)
        return EXIT_USAGE
    if args.max_steps is not None and args.max_steps < 1:
        print("error: --max-steps must be at least 1", file=sys.stderr)
        return EXIT_USAGE
    if args.budget < 0:
        print("error: --budget must not be negative", file=sys.stderr)
        return EXIT_USAGE
    providers, skipped = build_providers(roster, mock=args.mock)
    if route.provider_key not in providers:
        why = skipped.get(route.name) or skipped.get(route.provider_key) or "route is disabled or not configured"
        print(f"error: route '{route.name}' cannot run in {mode} mode ({why})", file=sys.stderr)
        return EXIT_USAGE
    limits = policy.agent
    if args.max_steps is not None:
        limits = type(limits)(
            max_steps=args.max_steps, context_chars=limits.context_chars, max_tokens=limits.max_tokens
        )
    run_id = args.run_id or uuid.uuid4().hex[:12]
    brief = Brief(goal=args.goal, context=args.context or "", done_criteria=tuple(args.done or ()))
    gate = ApprovalGate(policy, _approval_for(args))
    workspace = Workspace(args.workspace)
    toolset = build_toolset(
        workspace, commands=policy.commands, gate=gate, subtask_id="agent", read_only=args.read_only
    )
    breaker = BudgetBreaker(args.budget, args.max_iterations)
    print(f"Agent run {run_id}  route: {route.name}  mode: {mode}  workspace: {args.workspace}")
    with Memory(args.db) as memory:
        memory.start_run(run_id, f"agent: {_one_line(args.goal, 60)}", args.budget, mode)
        runner = AgentRunner(providers, policy=policy, audit=memory.audit)
        result = runner.run(
            [route],
            brief,
            toolset,
            breaker,
            run_id=run_id,
            limits=limits,
            on_event=None if args.json else _print_agent_event,
        )
        memory.finish_run(run_id, result.status, breaker.spent_usd, breaker.iterations, result.error)
    if args.json:
        print(json.dumps({"run_id": run_id, **result.to_dict()}, indent=2))
    else:
        print(format_agent_summary(result, run_id, mode, args.budget))
    if result.completed:
        return EXIT_OK
    return EXIT_PARTIAL if result.status in ("step_limit", "truncated") else EXIT_FAILED


def format_roster(roster: Roster, demotions: dict[str, set[str]] | None = None) -> str:
    demotions = demotions or {}
    pw = max([10] + [len(r.provider) for r in roster.routes])
    header = (
        f"{'Route':<22} {'Provider':<{pw}} {'Family':<8} {'Tier':>4} {'In/Mtok':>8} {'Out/Mtok':>9}  "
        f"{'Default for':<46} Notes"
    )
    lines = [header, "-" * len(header)]
    for r in sorted(roster.by_tier(), key=lambda r: not r.enabled):
        notes = []
        if roster.orchestrator == r.name:
            notes.append("orchestrator")
        if not r.enabled:
            notes.append("disabled")
        if r.billing == "subscription":
            notes.append("subscription")
        elif not r.price_verified:
            notes.append("price unverified")
        if r.escalate_to:
            notes.append(f"escalates to {r.escalate_to}")
        if demotions.get(r.name):
            notes.append("DEMOTED for " + ", ".join(sorted(demotions[r.name])))
        lines.append(
            f"{r.name:<22} {r.provider:<{pw}} {r.family:<8} {r.tier:>4} {r.input_cost_per_mtok:>8.2f} "
            f"{r.output_cost_per_mtok:>9.2f}  {', '.join(r.default_for) or '-':<46} "
            f"{'; '.join(notes)}".rstrip()
        )
    lines.append("")
    lines.append("Prices are USD per million tokens. Tier 1 is the cheapest. use_for and avoid texts: --long.")
    if any(r.billing == "subscription" for r in roster.routes):
        lines.append(
            "Subscription routes are paid by a flat plan: no per-token price, cost shows as 0 USD "
            "(not free; plan limits apply). Tokens are still counted."
        )
    return "\n".join(lines)


def _cmd_roster(args: argparse.Namespace) -> int:
    path = find_config("roster", args.roster)
    if args.check:
        try:
            roster = load_roster(path)
        except RosterError as exc:
            print(f"{path}: invalid roster")
            for problem in str(exc).split("; "):
                print(f"  error: {problem}")
            return EXIT_FAILED
        warnings = check_roster(roster)
        for warning in warnings:
            print(f"  warning: {warning}")
        print(
            "  default route per task type (lowest tier, then lowest price, then name, among enabled "
            "routes that list it in default_for; pins in policy.yaml win):"
        )
        for task_type in roster.task_types:
            listing = [r.name for r in roster.defaults_for(task_type) if r.enabled]
            then = f" (also listed: {', '.join(listing[1:])})" if len(listing) > 1 else ""
            print(f"    {task_type}: {listing[0] if listing else 'none, cheapest route'}{then}")
        enabled = sum(1 for r in roster.routes if r.enabled)
        disabled = len(roster.routes) - enabled
        print(
            f"{path}: {len(roster.routes)} routes ({enabled} enabled, {disabled} disabled), {len(warnings)} warning(s)"
        )
        return EXIT_OK
    roster = load_roster(path)
    with Memory(args.db) as memory:
        demotions = Ledger(memory).demotions()
    print(format_roster(roster, demotions))
    if args.long:
        for r in roster.by_tier():
            print(f"\n{r.name} ({r.model_id})\n  use for: {r.use_for}\n  avoid:   {r.avoid}")
    return EXIT_OK


def _cmd_ledger(args: argparse.Namespace) -> int:
    with Memory(args.db) as memory:
        ledger = Ledger(memory)
        if args.reset:
            removed = ledger.reset(args.route, args.task_type)
            print(f"Removed {removed} outcome(s) from the ledger.")
            return EXIT_OK
        print(format_ledger(ledger))
    return EXIT_OK


def _cmd_feedback(args: argparse.Namespace) -> int:
    from .learning import LABELS

    with Memory(args.db) as memory:
        if args.remove is not None:
            removed = memory.delete_feedback(feedback_id=args.remove)
            print(f"Removed {removed} feedback label(s).")
            return EXIT_OK if removed else EXIT_USAGE
        if args.list:
            rows = memory.feedback()
            if not rows:
                print("No feedback labels recorded.")
                return EXIT_OK
            header = f"{'Id':>4}  {'Run':<14} {'Subtask':<12} {'Route':<22} {'Task type':<15} {'Bucket':<8} Label"
            print(header)
            print("-" * len(header))
            for r in rows:
                note = f"  ({r['note']})" if r["note"] else ""
                print(
                    f"{r['feedback_id']:>4}  {r['run_id']:<14} {r['subtask_id']:<12} {r['route']:<22} "
                    f"{r['task_type']:<15} {r['difficulty'] or 'n/a':<8} {r['label']}{note}"
                )
            print("\nRemove a label with: earnedroute feedback --remove ID")
            return EXIT_OK
        if not (args.run_id and args.subtask_id and args.label):
            print("error: give RUN_ID SUBTASK_ID LABEL, or --list, or --remove ID", file=sys.stderr)
            return EXIT_USAGE
        if args.label not in LABELS:
            print(f"error: label must be one of {', '.join(LABELS)}", file=sys.stderr)
            return EXIT_USAGE
        row = next((s for s in memory.get_subtasks(args.run_id) if s["subtask_id"] == args.subtask_id), None)
        if row is None or not row.get("route") or not row.get("task_type"):
            print(f"error: no model subtask '{args.subtask_id}' in run '{args.run_id}' in {args.db}", file=sys.stderr)
            return EXIT_USAGE
        assigned = [
            e for e in memory.get_audit(args.run_id) if e.event == "assigned" and e.subtask_id == args.subtask_id
        ]
        difficulty = assigned[-1].data.get("difficulty") if assigned else None
        fid = memory.add_feedback(
            args.run_id, args.subtask_id, row["route"], row["task_type"], difficulty, args.label, args.note or ""
        )
    print(
        f"Feedback {fid}: {args.label} for {row['route']} on {row['task_type']}/{difficulty or 'n/a'} "
        f"(run {args.run_id}, subtask {args.subtask_id})."
    )
    if difficulty is None:
        print("Note: this run has no difficulty bucket recorded, so the label does not affect routing.")
    return EXIT_OK


SMOKE_PROMPT = "Reply with the single word OK."


def explain_error(exc: ProviderError, route) -> str:
    if getattr(route, "billing", "metered") == "subscription":
        # Subscription providers scrub tokens from their errors; the vendor detail is the useful part.
        return str(exc)[:300]
    if isinstance(exc, AuthError):
        return f"key rejected or not permitted (HTTP {exc.status_code})"
    if isinstance(exc, ProviderTimeout):
        return f"timeout after {route.timeout_s:.0f} s"
    if isinstance(exc, RateLimitError):
        return "rate limited, try again later"
    if exc.status_code in (400, 404):
        return f"model '{route.model_id}' not found or not permitted for this account (HTTP {exc.status_code})"
    return str(exc)[:160]


def run_smoke(roster: Roster, providers: dict, skipped: dict[str, str] | None = None) -> list[tuple[str, str, str]]:
    """One tiny call per enabled route. Returns (route, result, detail) with result ok, failed or skipped."""
    skipped = skipped or {}
    rows = []
    for r in roster.by_tier():
        if not r.enabled:
            continue
        provider = providers.get(r.provider_key)
        if provider is None:
            rows.append((r.name, "skipped", skipped.get(r.name, f"provider '{r.provider}' not configured")))
            continue
        try:
            resp = provider.complete(
                CompletionRequest(model=r.model_id, prompt=SMOKE_PROMPT, max_tokens=5, timeout_s=r.timeout_s)
            )
        except ProviderError as exc:
            rows.append((r.name, "failed", explain_error(exc, r)))
            continue
        cost = r.estimate_cost(resp.input_tokens, resp.output_tokens)
        price = "0 USD (subscription, not metered)" if r.billing == "subscription" else f"{cost:.6f} USD"
        rows.append(
            (
                r.name,
                "ok",
                f"{resp.input_tokens}+{resp.output_tokens} tokens, {price}, reply: {' '.join(resp.text.split())[:40]}",
            )
        )
    return rows


def _cmd_smoke(args: argparse.Namespace) -> int:
    roster = load_roster(find_config("roster", args.roster))
    providers, skipped = build_providers(roster, mock=args.mock)
    rows = run_smoke(roster, providers, skipped)
    for name, result, detail in rows:
        print(f"{name:<24} {result:<8} {detail}")
    if not rows:
        print("No enabled routes in the roster.")
    counts = {k: sum(r[1] == k for r in rows) for k in ("ok", "failed", "skipped")}
    print(f"{counts['ok']} ok, {counts['failed']} failed, {counts['skipped']} skipped")
    return EXIT_OK if counts["failed"] == 0 else EXIT_FAILED


def _cmd_init(args: argparse.Namespace) -> int:
    report = init_project(
        args.dir,
        env=os.environ,
        force=args.force,
        mock_only=args.mock_only,
        subscription=args.subscription,
        openai_model=args.openai_model,
        ollama_model=args.ollama_model,
    )
    print(f"Project folder: {report.directory}")
    print(f"Wrote: {', '.join(report.written) or 'nothing'}")
    print(f"Live routes enabled: {', '.join(report.live_enabled) or 'none (mock-only setup)'}")
    for note in report.notes:
        print(f"Note: {note}")
    here = report.directory.resolve() == Path.cwd().resolve()
    prefix = "" if here else f"cd {report.directory} && "
    print(f"Next: {prefix}earnedroute run job.yaml --mock --yes")
    print(f"Workspace job (agent workers, mock mode): {prefix}{WORKSPACE_COMMAND}")
    return EXIT_OK


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return json.dumps(value)


def _cmd_lessons(args: argparse.Namespace) -> int:
    import time

    import yaml

    from .lessons import APPROVED, PENDING, REJECTED, LessonStore

    with Memory(args.db) as memory:
        store = LessonStore.for_memory(memory)
        action = args.lessons_command
        if action == "list":
            status = None if args.all else APPROVED if args.approved else REJECTED if args.rejected else PENDING
            rows = store.entries(status)
            if not rows:
                print(f"No {status} lessons." if status else "No lessons.")
                return EXIT_OK
            header = (
                f"{'Id':>4}  {'Status':<9} {'Scope':<28} {'Seen':>4} {'Used':>4} {'First':>5} {'After':>5} "
                f"{'Failed':>6}  Lesson"
            )
            print(header)
            print("-" * len(header))
            for x in rows:
                u = x.uses
                print(
                    f"{x.lesson_id:>4}  {x.status:<9} {x.scope()[:28]:<28} {x.repeats:>4} {x.injected:>4} "
                    f"{u.get('first_pass', 0):>5} {u.get('after_rejection', 0):>5} {u.get('failed', 0):>6}  "
                    f"{x.text[:80]}"
                )
            print(
                "\nSeen: times the candidate was found. Used: times it was added to a brief, then how those "
                "subtasks ended\n(accepted first time, accepted after a rejection, failed). These are "
                "associations, not proof."
            )
            return EXIT_OK
        if action == "export":
            text = store.export_yaml()
            if args.out:
                Path(args.out).write_text(text, encoding="utf-8")
                print(f"Wrote {len(store.entries(APPROVED))} approved lesson(s) to {args.out}")
            else:
                print(text, end="")
            return EXIT_OK
        if action == "import":
            try:
                added, updated = store.import_yaml(Path(args.file).read_text(encoding="utf-8"))
            except (ValueError, yaml.YAMLError) as exc:
                print(f"error: {args.file}: {' '.join(str(exc).split())}", file=sys.stderr)
                return EXIT_USAGE
            print(f"Imported {added} new lesson(s), {updated} already known; all are approved.")
            return EXIT_OK
        lesson = store.get(args.id)
        if lesson is None:
            print(f"error: no lesson with id {args.id}", file=sys.stderr)
            return EXIT_USAGE
        if action == "show":
            print(f"Lesson {lesson.lesson_id} ({lesson.status}, {lesson.source} extraction)")
            print(f"Scope: {lesson.scope()}")
            print(f"Text: {lesson.text}")
            print(
                f"Seen {lesson.repeats} time(s); added to {lesson.injected} brief(s): "
                + (", ".join(f"{k} {v}" for k, v in sorted(lesson.uses.items())) or "none")
            )
            print("Evidence:")
            for e in store.evidence(lesson.lesson_id):
                print(f"  run {e['run_id']} subtask {e['subtask_id']} route {e['route']}: {e['notes'][:300]}")
            print("History:")
            for e in store.events(lesson.lesson_id):
                stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(e["ts"]))
                print(f"  {stamp}  {e['event']}" + (f": {e['detail']}" if e["detail"] else ""))
            return EXIT_OK
        if action == "approve":
            try:
                store.set_status(lesson.lesson_id, APPROVED, text=args.edit)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return EXIT_USAGE
            approved = store.get(lesson.lesson_id)
            print(f"Approved lesson {lesson.lesson_id}: {approved.text if approved else ''}")
        elif action == "reject":
            store.set_status(lesson.lesson_id, REJECTED)
            print(f"Rejected lesson {lesson.lesson_id}; it will not be used.")
        elif action == "remove":
            store.remove(lesson.lesson_id)
            print(f"Removed lesson {lesson.lesson_id}.")
        return EXIT_OK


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
    print(f"Audit trail for run {run['run_id']} (job: {run['job_name']}, mode: {run['mode']}, status: {run['status']})")
    for e in entries:
        ts = dt.datetime.fromtimestamp(e.ts, tz=dt.timezone.utc).strftime("%H:%M:%S")
        data = " ".join(f"{k}={_fmt(v)}" for k, v in e.data.items() if v is not None and v != "" and v != [])
        print(f"{e.seq:>4} {ts} {e.event:<22} {e.subtask_id or 'n/a':<10} {data}")
    return EXIT_OK


def _cmd_serve(args: argparse.Namespace) -> int:
    from .proxy import TOKEN_ENV, Proxy, ServeConfigError, is_local, load_serve_config, make_server

    token = os.environ.get(TOKEN_ENV) or None
    if not is_local(args.host) and not token:
        print(
            f"error: binding to {args.host} needs an access token: set {TOKEN_ENV} (clients send it as a Bearer token)",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.budget < 0:
        print("error: --budget must not be negative", file=sys.stderr)
        return EXIT_USAGE
    policy_path = find_config("policy", args.policy)
    roster = load_roster(find_config("roster", args.roster))
    policy = load_policy(policy_path)
    providers, skipped = build_providers(roster, mock=args.mock)
    mode = "mock" if args.mock else "live"
    if not providers:
        hint = "; ".join(f"{k}: {v}" for k, v in skipped.items()) or "no enabled routes"
        print(f"error: no route can run in {mode} mode ({hint})", file=sys.stderr)
        return EXIT_USAGE
    try:
        proxy = Proxy(
            roster,
            providers,
            policy=policy,
            config=load_serve_config(policy_path),
            db_path=args.db,
            budget_usd=args.budget,
            mode=mode,
        )
        server = make_server(proxy, args.host, args.port, token=token, quiet=args.quiet)
    except ServeConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    host, port = server.server_address[:2]
    print(
        f"earnedroute serve: http://{host}:{port}/v1  mode: {mode}  budget: {args.budget:.6f} USD  "
        f"verify: {proxy.config.verify}  auth: {'token' if token else 'none (local only)'}"
    )
    print(f"Run id: {proxy.run_id}  audit trail: earnedroute audit {proxy.run_id} --db {args.db}")
    for name, why in skipped.items():
        print(f"  skipped route {name}: {why}")
    sys.stdout.flush()

    def stop(signum, frame):  # SIGTERM stops the server cleanly, the same as Ctrl-C
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        proxy.finish()
        print(f"Stopped. Spent {proxy.breaker.spent_usd:.6f} USD in {proxy.breaker.iterations} model calls.")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="earnedroute", description=__doc__)
    parser.add_argument("--version", action="version", version=f"earnedroute {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a job file (agent workers if it has a workspace, else single calls)")
    run.add_argument("job", help="path to a job YAML file")
    run.add_argument("--mock", action="store_true", help="use the deterministic mock provider only")
    run.add_argument("--budget", type=float, help="run budget in USD (overrides the job file)")
    run.add_argument("--max-iterations", type=int, help="cap on model calls for the run")
    group = run.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="approve every action that needs approval")
    group.add_argument("--no-approve", action="store_true", help="deny every action that needs approval")
    run.add_argument("--roster", help="role roster YAML (default: ./roster.yaml, ./config/, packaged)")
    run.add_argument("--policy", help="action policy YAML (default: ./policy.yaml, ./config/, packaged)")
    run.add_argument("--db", default=default_db(), help="SQLite file for memory and audit log")
    run.add_argument("--json", action="store_true", help="print the result as JSON")
    run.add_argument("--run-id", help="use this run id instead of a random one")
    run.add_argument("--workspace", help="folder agent workers work in (overrides the job's workspace)")
    run.add_argument(
        "--in-place",
        action="store_true",
        help="let agents change the workspace folder itself instead of a working copy",
    )
    run.add_argument("--runs-dir", default="earnedroute-runs", help="where working copies are made")
    run.set_defaults(func=_cmd_run)

    agent = sub.add_parser("agent", help="run one agent worker in a workspace folder (tools, then a report)")
    agent.add_argument("--workspace", required=True, help="folder the agent may read, change and run commands in")
    agent.add_argument("--route", required=True, help="route name from the roster")
    agent.add_argument("--goal", required=True, help="what the agent should achieve")
    agent.add_argument("--context", help="extra context for the brief")
    agent.add_argument("--done", action="append", metavar="CRITERION", help="a done criterion (repeat for several)")
    agent.add_argument("--mock", action="store_true", help="use the deterministic mock provider only")
    agent.add_argument("--budget", type=float, default=0.10, help="budget in USD (default 0.10)")
    agent.add_argument("--max-steps", type=int, help="cap on agent model calls (default: policy agent.max_steps)")
    agent.add_argument("--max-iterations", type=int, help="cap on model call attempts, retries included")
    agent.add_argument(
        "--read-only", action="store_true", help="only list_dir, read_file, search and allow-listed commands"
    )
    agent_group = agent.add_mutually_exclusive_group()
    agent_group.add_argument("--yes", action="store_true", help="approve every command that needs approval")
    agent_group.add_argument("--no-approve", action="store_true", help="deny every command that needs approval")
    agent.add_argument("--roster", help="role roster YAML (default: ./roster.yaml, ./config/, packaged)")
    agent.add_argument("--policy", help="action policy YAML (default: ./policy.yaml, ./config/, packaged)")
    agent.add_argument("--db", default=default_db(), help="SQLite file for memory and audit log")
    agent.add_argument("--json", action="store_true", help="print the result as JSON")
    agent.add_argument("--run-id", help="use this run id instead of a random one")
    agent.set_defaults(func=_cmd_agent)

    roster = sub.add_parser("roster", help="show the role roster, with ledger demotions marked")
    roster.add_argument("--roster")
    roster.add_argument("--check", action="store_true", help="validate the roster and explain problems")
    roster.add_argument("--db", default=default_db())
    roster.add_argument("--long", action="store_true", help="also print use_for and avoid texts")
    roster.set_defaults(func=_cmd_roster)

    ledger = sub.add_parser("ledger", help="show outcomes per route and task type")
    ledger.add_argument("--db", default=default_db())
    ledger.add_argument("--reset", action="store_true", help="delete recorded outcomes")
    ledger.add_argument("--route", help="with --reset: only this route")
    ledger.add_argument("--task-type", help="with --reset: only this task type")
    ledger.set_defaults(func=_cmd_ledger)

    feedback = sub.add_parser("feedback", help="label the route of a subtask: too-strong, just-right, too-weak")
    feedback.add_argument("run_id", nargs="?")
    feedback.add_argument("subtask_id", nargs="?")
    feedback.add_argument("label", nargs="?", help="too-strong, just-right or too-weak")
    feedback.add_argument("--note", help="free text kept with the label")
    feedback.add_argument("--list", action="store_true", help="show stored labels")
    feedback.add_argument("--remove", type=int, metavar="ID", help="delete one label by its id")
    feedback.add_argument("--db", default=default_db())
    feedback.set_defaults(func=_cmd_feedback)

    lessons = sub.add_parser("lessons", help="review, approve and share lessons from review rejections")
    lsub = lessons.add_subparsers(dest="lessons_command", required=True)
    listing = lsub.add_parser("list", help="list lessons (pending by default)")
    group = listing.add_mutually_exclusive_group()
    group.add_argument("--pending", action="store_true", help="candidates waiting for approval (default)")
    group.add_argument("--approved", action="store_true", help="lessons in use")
    group.add_argument("--rejected", action="store_true", help="rejected candidates")
    group.add_argument("--all", action="store_true", help="every lesson")
    for name, text in (
        ("show", "show one lesson with its evidence and history"),
        ("approve", "approve a candidate so later briefs can use it"),
        ("reject", "reject a candidate; it is kept but never used"),
        ("remove", "delete a lesson and its counts"),
    ):
        cmd = lsub.add_parser(name, help=text)
        cmd.add_argument("id", type=int)
        if name == "approve":
            cmd.add_argument("--edit", metavar="TEXT", help="replace the lesson text before approving")
    export = lsub.add_parser("export", help="write approved lessons as YAML")
    export.add_argument("--out", metavar="FILE", help="file to write (default: print)")
    imp = lsub.add_parser("import", help="add lessons from a YAML file as approved")
    imp.add_argument("file")
    for cmd in lsub.choices.values():
        cmd.add_argument("--db", default=default_db())
    lessons.set_defaults(func=_cmd_lessons)

    smoke = sub.add_parser("smoke", help="one tiny call per enabled route to check account access")
    smoke.add_argument("--roster")
    smoke.add_argument("--mock", action="store_true", help="use the mock provider")
    smoke.set_defaults(func=_cmd_smoke)

    init = sub.add_parser("init", help="write a project folder (roster, policy, sample jobs, a workspace job)")
    init.add_argument("--dir", default=".", help="target folder (default: current folder)")
    init.add_argument("--force", action="store_true", help="overwrite existing files")
    init.add_argument("--mock-only", action="store_true", help="ignore keys in the environment")
    init.add_argument(
        "--subscription",
        action="store_true",
        help="add subscription routes (Claude, GPT, Gemini) for each official CLI you are signed in to",
    )
    init.add_argument("--openai-model", help="add an OpenAI route with this model id (needs OPENAI_API_KEY)")
    init.add_argument("--ollama-model", help="add an Ollama route with this model id (needs OLLAMA_HOST)")
    init.set_defaults(func=_cmd_init)

    audit = sub.add_parser("audit", help="print the audit trail of a run")
    audit.add_argument("run_id")
    audit.add_argument("--db", default=default_db())
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=_cmd_audit)

    serve = sub.add_parser("serve", help="local OpenAI-compatible proxy that routes each request (docs/proxy.md)")
    serve.add_argument(
        "--host", default="127.0.0.1", help="bind address (default 127.0.0.1; any other needs EARNEDROUTE_SERVE_TOKEN)"
    )
    serve.add_argument("--port", type=int, default=8787, help="port (default 8787, 0 for any free port)")
    serve.add_argument("--budget", type=float, default=1.0, help="server-wide budget in USD (default 1.0)")
    serve.add_argument("--roster", help="role roster YAML (default: ./roster.yaml, ./config/, packaged)")
    serve.add_argument("--policy", help="policy YAML with the optional serve section (default: discovery)")
    serve.add_argument("--mock", action="store_true", help="use the deterministic mock provider only")
    serve.add_argument("--db", default=default_db(), help="SQLite file for the audit log and the ledger")
    serve.add_argument("--quiet", action="store_true", help="do not log one line per request to stderr")
    serve.set_defaults(func=_cmd_serve)

    from .cli_receipts import add_parsers  # receipts and resume (docs/receipts-and-resume.md)

    add_parsers(sub, default_db())

    from .dashboard import add_parser as add_dashboard_parser  # read-only dashboard (docs/dashboard.md)

    add_dashboard_parser(sub, default_db())
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
    except (RosterError, JobError, PolicyError, OSError) as exc:
        print(f"error: {' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_USAGE
    except sqlite3.Error as exc:
        db = getattr(args, "db", None)
        print(f"error: database {db or ''} could not be used: {exc}", file=sys.stderr)
        return EXIT_USAGE
