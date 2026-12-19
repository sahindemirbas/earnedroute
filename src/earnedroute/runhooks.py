"""Orchestrator hooks for check receipts, pre-checks and resume.

Orchestrator inherits these methods. They run before a subtask starts, after it
finishes, around the reviewer's commands and at the start and end of a run, so
the run loop itself stays as it was apart from the calls into them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .planner import AGENT_MODE, Job, Subtask
from .providers.base import ToolCall
from .receipts import (
    BLOCKED,
    NO_EVIDENCE,
    NOT_EXECUTED,
    PASSED,
    PendingCheck,
    ReceiptStore,
    criterion_command,
    path_digests,
    record_commands,
    tree_hash,
)
from .resume import RunState, RunStateStore, check_resumable, config_hash
from .tools import build_toolset
from .workcopy import WorkingCopy, throwaway_copy

if TYPE_CHECKING:  # pragma: no cover
    from .orchestrator import RunResult, SubtaskResult

PRECHECK_PASSED = "precheck_passed"  # the acceptance commands already passed; no worker ran


@dataclass
class ResumeContext:
    state: RunState
    work: WorkingCopy | None
    spent_usd: float
    iterations: int
    warnings: list[str] = field(default_factory=list)


class RunHooks:
    """Mixin for Orchestrator. Expects memory, gate, roster, _work and _audit from the orchestrator."""

    _resume_ctx: ResumeContext | None = None
    _plan_saved: bool = False

    # stores, created on first use so that Orchestrator.__init__ stays untouched

    @property
    def receipt_store(self) -> ReceiptStore:
        store = getattr(self, "_receipt_store", None)
        if store is None or store.memory is not self.memory:
            store = self._receipt_store = ReceiptStore(self.memory)
        return store

    @property
    def run_state(self) -> RunStateStore:
        return RunStateStore(self.memory.conn)

    def config_hashes(self) -> tuple[str, str]:
        return config_hash(self.roster), config_hash(self.gate.policy)

    # run start and end

    def _begin_run(
        self, run_id: str, job: Job, budget: float, mode: str, cap: int | None, breaker: Any, notes: list[str]
    ) -> bool:
        """Before the run record is written. Returns True for a resumed run (record already exists)."""
        self._plan_saved = False
        ctx = self._resume_ctx
        if ctx is None:
            return False
        breaker.spent_usd = ctx.spent_usd
        breaker.iterations = ctx.iterations
        self.memory.conn.execute(
            "UPDATE runs SET status = 'running', budget_usd = ?, finished_at = NULL, "
            "stop_reason = NULL WHERE run_id = ?",
            (budget, run_id),
        )
        self.memory.conn.commit()
        self._plan_saved = True
        notes.extend(ctx.warnings)
        reloaded = sorted(k for k, v in ctx.state.results.items() if self._accepted(v))
        self._audit(
            run_id,
            "run_resumed",
            budget_usd=budget,
            spent_usd=ctx.spent_usd,
            iterations=ctx.iterations,
            max_iterations=cap,
            reloaded=reloaded or None,
            warnings=ctx.warnings or None,
            workspace=None if ctx.work is None else str(ctx.work.path),
        )
        return True

    def _record_run_state(self, run_id: str, job: Job, cap: int | None) -> None:
        roster_hash, policy_hash = self.config_hashes()
        work = self._work
        self.run_state.start(
            run_id,
            job,
            roster_hash,
            policy_hash,
            cap,
            None if work is None else str(work.path),
            None if work is None else str(work.source),
            bool(work and work.in_place),
            dict(work.before) if work is not None else None,
        )

    def _after_run(self, result: RunResult) -> None:
        """Attach receipts and say whether the final files are the ones the last passing check ran on."""
        ctx, self._resume_ctx = self._resume_ctx, None
        result.resumed = ctx is not None
        if ctx is not None and ctx.state.plan_source:
            result.plan_source = ctx.state.plan_source
        by_subtask: dict[str, list[dict[str, Any]]] = {}
        for receipt in self.receipt_store.for_run(result.run_id):
            by_subtask.setdefault(receipt.subtask_id or "", []).append(receipt.summary())
        for res in result.subtasks:
            res.checks = by_subtask.get(res.subtask_id, res.checks)
        if result.workspace is None:
            return
        accepted = [r for r in result.subtasks if r.status in ("done", PRECHECK_PASSED)]
        if not accepted:
            return
        last = accepted[-1]
        passing = [c for c in by_subtask.get(last.subtask_id, []) if c["state"] == PASSED and c["tree_hash"]]
        if not passing:
            return
        if passing[-1]["tree_hash"] == tree_hash(result.workspace):
            result.evidence = "current"
            return
        result.evidence = "stale"
        message = (
            f"files changed after the last passing check of subtask {last.subtask_id} "
            f"(receipt {passing[-1]['seq']}); the final files were not checked"
        )
        result.notes.append(message)
        self._audit(result.run_id, "evidence_stale", last.subtask_id, receipt=passing[-1]["seq"])

    # around each subtask

    @staticmethod
    def _accepted(result: dict[str, Any]) -> bool:
        return result.get("status") in ("done", "unreviewed", PRECHECK_PASSED)

    def _before_subtask(
        self, run_id: str, plan: list[Subtask], plan_source: str, subtask: Subtask, results: dict[str, SubtaskResult]
    ) -> bool:
        """Returns True when the subtask needs no worker: reloaded from a stopped run, or the pre-check passed."""
        if not self._plan_saved:
            self.run_state.save_plan(run_id, plan, plan_source)
            self._plan_saved = True
        ctx = self._resume_ctx
        if ctx is not None:
            saved = ctx.state.results.get(subtask.id)
            if saved is not None and self._accepted(saved):
                res = results[subtask.id]
                known = {f.name for f in dataclasses.fields(res)}
                for name, value in saved.items():
                    if name in known:
                        setattr(res, name, value)
                self._audit(run_id, "subtask_reloaded", subtask.id, status=res.status)
                return True
        if not getattr(self.gate.policy, "precheck", False) or self._work is None:
            return False
        if subtask.tool is not None or subtask.effective_mode(True) != AGENT_MODE:
            return False
        if any(results[d].status not in ("done", "unreviewed", PRECHECK_PASSED) for d in subtask.depends_on):
            return False
        commands = [c for c in (criterion_command(d) for d in subtask.done_criteria) if c]
        if not commands or len(commands) != len(subtask.done_criteria):
            return False  # only when every done criterion is a command can a pass mean nothing needs to change
        return self._precheck(run_id, subtask, commands, results[subtask.id])

    def _precheck(self, run_id: str, subtask: Subtask, commands: list[str], res: SubtaskResult) -> bool:
        assert self._work is not None
        pending: list[PendingCheck] = []
        files = subtask.reviewer_files
        replace = path_digests(self._work.path, files) if files else None
        with throwaway_copy(self._work.path, overlay=files) as copy:
            toolset = record_commands(
                build_toolset(
                    copy, commands=self.gate.policy.commands, gate=self.gate, subtask_id=subtask.id, read_only=True
                ),
                copy,
                pending,
                replace=replace,
            )
            for command in commands:
                toolset.execute(ToolCall(f"precheck-{subtask.id}", "run_command", {"command": command}))
        receipts = self._store_checks(run_id, subtask.id, "precheck", None, pending)
        states = [r.state for r in receipts]
        self._audit(
            run_id,
            "precheck",
            subtask.id,
            commands=commands,
            states=states,
            reasons=[r.reason for r in receipts if r.reason] or None,
        )
        if states and all(s == PASSED for s in states):
            res.status = PRECHECK_PASSED
            res.mode = AGENT_MODE
            res.goal = " ".join(subtask.prompt.split())[:200]
            res.reason = "the acceptance commands already pass; no worker ran, no model call, no cost"
            res.review_status = PASSED
            res.checks = [r.summary() for r in receipts]
            self._finish_subtask(run_id, res)
            return True
        if any(s in NO_EVIDENCE for s in states):
            res.review_notes = "pre-check could not run: " + "; ".join(r.reason for r in receipts if r.reason)
        return False

    def _save_subtask_state(self, run_id: str, res: SubtaskResult) -> None:
        self.run_state.finish_subtask(run_id, res.to_dict(), None if self._work is None else str(self._work.path))

    # reviewer commands

    def _review_toolset(
        self, toolset: Any, copy: Path, pending: list[PendingCheck], replace: Mapping[str, str | None] | None = None
    ) -> Any:
        return record_commands(toolset, copy, pending, replace=replace)

    def _store_checks(
        self, run_id: str, subtask_id: str, kind: str, route: str | None, pending: list[PendingCheck]
    ) -> list[Any]:
        out = []
        for p in pending:
            out.append(
                self.receipt_store.add(
                    run_id,
                    subtask_id=subtask_id,
                    kind=kind,
                    command=p.command,
                    state=p.state,
                    exit_code=p.exit_code,
                    reason=p.reason,
                    output=p.output,
                    started_at=p.started_at,
                    finished_at=p.finished_at,
                    route=route,
                    tree=p.tree,
                )
            )
            self._audit(
                run_id,
                "check_receipt",
                subtask_id,
                kind=kind,
                command=p.command,
                state=p.state,
                exit_code=p.exit_code,
                reason=p.reason or None,
                receipt=out[-1].seq,
            )
        return out

    def _review_evidence(
        self, run_id: str, subtask_id: str, route: str | None, pending: list[PendingCheck], res: SubtaskResult
    ) -> str | None:
        """Store the reviewer's checks. Returns blocked or not_executed when none of them ran but some were stopped:
        the verdict then rests on no executed check and must not grade the route either way."""
        receipts = self._store_checks(run_id, subtask_id, "review_command", route, pending)
        res.checks = [r.summary() for r in receipts]
        states = {r.state for r in receipts}
        if not states or states - NO_EVIDENCE:
            return None
        return BLOCKED if BLOCKED in states else NOT_EXECUTED

    # resume

    def resume(
        self,
        run_id: str,
        *,
        budget_usd: float | None = None,
        max_iterations: int | None = None,
        allow_config_change: bool = False,
        accept_workspace_changes: bool = False,
    ) -> RunResult:
        """Continue a run that stopped. `budget_usd` and `max_iterations` add to what the run had left."""
        state = self.run_state.load(run_id)
        run = self.memory.get_run(run_id)
        roster_hash, policy_hash = self.config_hashes()
        warnings = check_resumable(
            state,
            run,
            roster_hash=roster_hash,
            policy_hash=policy_hash,
            allow_config_change=allow_config_change,
            accept_workspace_changes=accept_workspace_changes,
        )
        assert state is not None and run is not None
        work = None
        if state.workspace is not None:
            work = WorkingCopy(
                Path(state.workspace_source or state.workspace), Path(state.workspace), state.in_place, state.before
            )
        if budget_usd is not None and budget_usd < 0:
            raise ValueError("--budget must not be negative")
        total = float(run["budget_usd"] or 0.0) + (budget_usd or 0.0)
        iterations = int(run["iterations"] or 0)
        cap = state.max_iterations
        if max_iterations is not None:
            cap = (cap or iterations) + max_iterations
        job = state.job
        if state.plan is not None:
            job = dataclasses.replace(job, subtasks=tuple(state.plan))
        self._resume_ctx = ResumeContext(state, work, float(run["spent_usd"] or 0.0), iterations, warnings)
        try:
            return self.run(
                job,
                budget_usd=total,
                max_iterations=cap,
                run_id=run_id,
                workspace=None if work is None else str(work.source),
                in_place=state.in_place,
            )
        finally:
            self._resume_ctx = None
