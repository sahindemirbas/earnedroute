"""Wire roster, assignment, verification, ledger, budget, approval and memory together.

One subtask goes through these steps:

1. Route: the orchestrator model's assignment, a declared route, or the
   deterministic fallback (pin, then ledger, then roster default).
2. Produce on that route (with retry and failover for transport errors).
3. Verify: deterministic checks first, then a reviewer from another family.
4. One fix round on the same route if verification fails.
5. If it still fails, grade the route bad and escalate once to the next
   stronger route for the same task type (max_escalations allows more steps up
   the escalate_to chain; the default is one).
6. Record the grade (good, ok, bad) in the outcome ledger.

In a job with a workspace, subtasks run as agent workers (AgentRunner) one at a
time in dependency order, in a working copy of the folder unless in_place is
set. The reviewer of an agent subtask is itself an agent from another family,
with the read-only tool set, on its own throwaway copy of the worker's folder,
and must return a structured verdict. A worker that hits its step limit is not
graded, the same as a cut-off reply.

A reply cut off at max_tokens is never reviewed or graded: the call is retried
once on the same route with double the limit (capped by the policy's
max_output_tokens). If it is still cut off the subtask ends as `truncated`
with no ledger entry and no escalation, because the limit was too small, not
the route too weak. With agent.escalate_on_truncation a cut-off agent worker
moves to the next route in the escalation chain instead, still ungraded.
"""

from __future__ import annotations

import dataclasses
import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .agent import (
    BUDGET_EXHAUSTED,
    COMPLETED,
    ITERATION_LIMIT,
    STEP_LIMIT,
    TRUNCATED,
    AgentResult,
    AgentRunner,
    Brief,
)
from .approval import AUTO, NEEDS_APPROVAL, ApprovalCallback, ApprovalGate, Policy, ProposedAction, deny_all
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .difficulty import estimate_subtask
from .learning import Learner
from .ledger import BAD, GOOD, OK, Ledger
from .lessons import EXTRACT_MAX_TOKENS, LessonKeeper
from .memory import Memory
from .parallel import current_override, run_parallel
from .planner import (
    AGENT_MODE,
    DOCUMENT_CONTEXT_CHARS,
    AssignmentPlanner,
    Document,
    Job,
    JobError,
    Planner,
    PlanningError,
    Subtask,
)
from .providers.base import CompletionRequest, Provider
from .providers.mock import MockProvider
from .receipts import PASSED, VALID, PendingCheck, path_digests, quoted_criterion_command
from .resilience import AllModelsFailed, CallOutcome, RateLimiter, ResilientCaller, RetryPolicy
from .review import (
    AGENT_REVIEW_GOAL,
    AGENT_REVIEW_SYSTEM_PROMPT,
    AgentVerdict,
    build_agent_review_context,
    build_agent_revision_context,
    build_receipt_recheck_context,
    build_review_prompt,
    build_revision_prompt,
    parse_agent_verdict,
    parse_verdict,
)
from .roles import (
    DEPTH_CHECKS,
    DEPTH_THOROUGH,
    PLAN_VERIFY_MAX_TOKENS,
    PLAN_VERIFY_SYSTEM_PROMPT,
    RISK_ORDER,
    SECURITY_REVIEW_MAX_FILE_CHARS,
    SECURITY_REVIEW_SYSTEM_PROMPT,
    PlanVerdict,
    assess_risk,
    build_plan_revision_note,
    build_plan_verify_prompt,
    build_security_review_prompt,
    effort_for,
    parse_plan_verdict,
)
from .roster import Roster, Route
from .runhooks import PRECHECK_PASSED, RunHooks
from .sandbox import SandboxError, check_sandbox
from .selection import REVIEW_TASK_TYPE, NoRouteError, RouteSelector, estimate_tokens
from .tools import build_toolset
from .workcopy import WorkingCopy, throwaway_copy, tracked_snapshot, workspace_listing

DEFAULT_BUDGET_USD = 1.0
DEFAULT_MAX_ITERATIONS = 50
PLAN_MAX_TOKENS = 3000  # room for an eight subtask plan with briefs
PLAN_SUBTASK_ID = "_plan"
FALLBACK_TASK_TYPE = "reasoning"
FALLBACK_SUBTASK_ID = "goal"
DEFAULT_SYSTEM_PROMPT = "You are one step in a multi-step job. Answer the task directly and concisely."

DEFAULT_RUNS_DIR = "earnedroute-runs"  # working copies of workspace jobs go here
PRIOR_REPORT_CHARS = 1200  # of each earlier subtask's report in an agent brief
PRIOR_CONTEXT_CHARS = 6000  # of all earlier results together
PRIOR_FILES = 30
REVIEW_CLOSING = "Check the work with the tools, then reply with only the JSON verdict."
EventFn = Callable[[str, dict[str, Any]], None]

# The role whose effort level applies to each model call purpose.
PURPOSE_ROLES = {"assign": "planner", "produce": "worker", "review": "reviewer",
                 "verify_plan": "plan_verifier", "security_review": "security_reviewer", "lesson": "planner"}

# Returned by _agent_attempt when a cut-off worker reply should move to the next route (agent.escalate_on_truncation).
TRUNCATED_NEXT = "truncated_next"


class PlanNotReady(PlanningError):
    """The plan verifier still asked for changes after one revision and policy says stop."""


# Statuses whose output dependents may use.
USABLE_STATUSES = frozenset({"done", "unreviewed", PRECHECK_PASSED})


@dataclass(frozen=True)
class ToolCall:
    """What a deterministic tool step receives."""

    run_id: str
    subtask: Subtask
    payload: dict[str, Any]
    inputs: dict[str, str]
    documents: tuple[Document, ...]


ToolFn = Callable[[ToolCall], Any]
# A check gets the output text and returns None when it passes, or a short problem description.
CheckFn = Callable[[str], "str | None"]


@dataclass
class SubtaskResult:
    subtask_id: str
    task_type: str
    status: str = "not_run"
    route: str | None = None
    assigned_by: str | None = None  # orchestrator, declared, pin, roster_default, tool
    reason: str = ""
    reviewer: str | None = None
    review_status: str = "not_reviewed"
    review_notes: str = ""
    approval_status: str | None = None
    escalated_from: str | None = None
    grades: dict[str, str] = field(default_factory=dict)  # route to ledger grade for this subtask
    output: str = ""
    cost_usd: float = 0.0
    calls: int = 0
    error: str | None = None
    mode: str = "call"  # call or agent
    goal: str = ""  # the brief's goal (agent subtasks)
    steps: int = 0  # agent model turns, worker only
    tool_calls: int = 0
    files_changed: list[str] = field(default_factory=list)
    review_criteria: list[dict[str, Any]] = field(default_factory=list)  # per done criterion: met, evidence
    difficulty: str | None = None  # simple, medium or complex (difficulty.py)
    probe: str | None = None  # route tried as a probe for this subtask (learning.py)
    risk: str | None = None  # low, medium or high (model subtasks)
    risk_source: str = ""  # declared, orchestrator, rule_action, rule_paths, default
    risk_reason: str = ""
    review_depth: str | None = None  # checks, review or thorough, from the policy's risk table
    security: bool = False  # the security reviewer runs as well
    security_reviewer: str | None = None
    security_status: str = "not_run"  # not_run, passed, failed, no_route, reviewer_failed, reviewer_truncated
    security_notes: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)  # check receipts: command, state, tree hash
    lessons: list[int] = field(default_factory=list)  # approved lesson ids added to the brief (lessons.py)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunResult:
    run_id: str
    job_name: str
    status: str  # completed, partial, failed
    stop_reason: str | None
    subtasks: list[SubtaskResult]
    budget_usd: float
    spent_usd: float
    iterations: int
    max_iterations: int | None
    simulated: bool
    notes: list[str] = field(default_factory=list)
    plan_source: str = "declared"  # declared or orchestrator
    planning: SubtaskResult | None = None
    demoted: list[str] = field(default_factory=list)  # "route/task_type" demoted during this run
    workspace: str | None = None  # folder the agents worked in (the working copy unless in_place)
    workspace_source: str | None = None  # the job's folder
    in_place: bool = False
    changes: list[str] = field(default_factory=list)  # one line per changed file
    probes: list[str] = field(default_factory=list)  # "subtask_id/route" probe assignments in this run
    plan_verification: list[dict[str, Any]] = field(default_factory=list)  # one entry per plan verifier verdict
    evidence: str | None = None  # current or stale: last passing check against the final files (receipts.py)
    resumed: bool = False

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.budget_usd - self.spent_usd)

    def get(self, subtask_id: str) -> SubtaskResult:
        for res in self.subtasks:
            if res.subtask_id == subtask_id:
                return res
        raise KeyError(subtask_id)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["remaining_usd"] = self.remaining_usd
        return data


class Orchestrator(RunHooks):
    def __init__(
        self,
        roster: Roster,
        providers: Mapping[str, Provider],
        *,
        memory: Memory | None = None,
        policy: Policy | None = None,
        approval: ApprovalCallback = deny_all,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rate_limiters: Mapping[str, RateLimiter] | None = None,
        max_revisions: int = 1,
        review_enabled: bool = True,
        escalation_enabled: bool = True,
        max_escalations: int = 1,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        tools: Mapping[str, ToolFn] | None = None,
        checks: Mapping[str, CheckFn] | None = None,
        max_plan_subtasks: int = 8,
        runs_dir: str | Path = DEFAULT_RUNS_DIR,
        on_event: EventFn | None = None,
    ) -> None:
        self.roster = roster
        self.providers = dict(providers)
        self.memory = memory or Memory()
        self.ledger = Ledger(self.memory)
        # Without a policy file only plain generation and tool steps run unattended.
        policy = policy or Policy(actions={"generate": AUTO, "tool": AUTO})
        self.gate = ApprovalGate(policy, approval)
        self.selector = RouteSelector(roster, ledger=self.ledger, pins=policy.pins,
                                      available_providers=self.providers.keys())
        self.learner = Learner(self.memory, policy.routing)
        self.selector.learner = self.learner
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = dict(rate_limiters or {})
        self.max_revisions = max_revisions
        self.review_enabled = review_enabled
        self.escalation_enabled = escalation_enabled
        if max_escalations < 1:
            raise ValueError("max_escalations must be at least 1")
        self.max_escalations = max_escalations  # steps up the escalate_to chain per subtask
        self.system_prompt = system_prompt
        self.tools = dict(tools or {})
        self.checks = dict(checks or {})
        self.max_plan_subtasks = max_plan_subtasks
        self.runs_dir = Path(runs_dir)
        self.on_event = on_event
        runner_args = dict(policy=policy, retry=self.retry, sleep=sleep, rate_limiters=self.rate_limiters,
                           audit=self.memory.audit)
        self.agent_runner = AgentRunner(self.providers, **runner_args)
        self.review_runner = AgentRunner(self.providers, system_prompt=AGENT_REVIEW_SYSTEM_PROMPT, role="reviewer",
                                         **runner_args)
        self._work: WorkingCopy | None = None  # set for the duration of a workspace run
        self.roles = policy.roles
        self.agent_runner.effort_for = lambda route: self._effort("worker", route)
        self.review_runner.effort_for = lambda route: self._effort("reviewer", route)
        self._plan_checks: list[dict[str, Any]] = []
        self.lessons = LessonKeeper(self.memory, policy.lessons,
                                    self._known_secrets() if policy.lessons.enabled else ())
        self._breaker: BudgetBreaker | None = None  # the current run's breaker, for lesson phrasing calls

    @property
    def _work(self) -> Any:
        """The run's working copy, or on a parallel worker thread the subtask's isolated copy (parallel.py)."""
        override = current_override()
        return override if override is not None else self._run_work

    @_work.setter
    def _work(self, value: WorkingCopy | None) -> None:
        self._run_work = value

    @property
    def simulated(self) -> bool:
        return bool(self.providers) and all(isinstance(p, MockProvider) for p in self.providers.values())

    def run(
        self,
        job: Job,
        *,
        budget_usd: float | None = None,
        max_iterations: int | None = None,
        run_id: str | None = None,
        workspace: str | Path | None = None,
        in_place: bool = False,
    ) -> RunResult:
        """Run a job. `workspace` overrides job.workspace; with a workspace, subtasks run as agents
        in a working copy under runs_dir (or in the folder itself when in_place is true)."""
        declared = bool(job.subtasks)
        plan = Planner(self.roster.task_types).plan(job) if declared else []
        self._check_plan(plan)
        budget = next(v for v in (budget_usd, job.budget_usd, DEFAULT_BUDGET_USD) if v is not None)
        cap = next(v for v in (max_iterations, job.max_iterations, DEFAULT_MAX_ITERATIONS) if v is not None)
        breaker = BudgetBreaker(budget, cap)
        run_id = run_id or uuid.uuid4().hex[:12]
        mode = "mock" if self.simulated else "live"
        plan_source = "declared" if declared else "orchestrator"
        results = {s.id: SubtaskResult(s.id, s.task_type) for s in plan}
        planning: SubtaskResult | None = None
        notes: list[str] = []
        demoted: list[str] = []
        source = workspace if workspace is not None else job.workspace
        self._work = None
        self._plan_checks = []
        if source is not None:
            try:
                check_sandbox(self.gate.policy.commands)
            except SandboxError as exc:
                raise JobError(f"command sandbox: {exc}") from exc
            try:
                self._work = (self._resume_ctx.work if self._resume_ctx is not None and self._resume_ctx.work else
                              WorkingCopy.prepare(source, in_place=in_place, runs_dir=self.runs_dir, run_id=run_id))
            except (ValueError, OSError) as exc:
                raise JobError(f"workspace: {exc}") from exc
            if in_place:
                notes.append(f"in-place run: agents changed files in {self._work.path} directly")
            else:
                notes.append(f"working copy: {self._work.path}; the original folder {self._work.source} "
                             "was not changed")
        self.lessons.start(self._work.source.name if self._work is not None else job.name)
        self._breaker = breaker

        if not self._begin_run(run_id, job, budget, mode, cap, breaker, notes):
            self.memory.start_run(run_id, job.name, budget, mode)
            self._audit(run_id, "run_started", job=job.name, mode=mode, budget_usd=budget, max_iterations=cap,
                        plan_source=plan_source, plan=[s.id for s in plan] or None,
                        documents=[d.name for d in job.documents] or None,
                        workspace=None if self._work is None else str(self._work.path),
                        workspace_source=None if self._work is None else str(self._work.source))
            self._record_run_state(run_id, job, cap)
        stop_reason: str | None = None
        for doc in job.documents:
            if len(doc.content) > DOCUMENT_CONTEXT_CHARS:
                notes.append(f"document {doc.name} truncated to {DOCUMENT_CONTEXT_CHARS} of "
                             f"{len(doc.content)} characters for the workers")
                self._audit(run_id, "document_truncated", document=doc.name, chars=len(doc.content),
                            kept=DOCUMENT_CONTEXT_CHARS)
        try:
            if not declared:
                planning = SubtaskResult(PLAN_SUBTASK_ID, "orchestration")
                try:
                    plan = self._orchestrator_plan(run_id, job, breaker, planning, notes)
                except PlanNotReady:
                    raise
                except PlanningError as exc:
                    plan = self._fallback_plan(run_id, job, planning, exc, notes)
                    plan_source = "fallback"
                results = {s.id: SubtaskResult(s.id, s.task_type) for s in plan}
            workers = self.gate.policy.parallel.max_workers
            if workers > 1 and len(plan) > 1:
                run_parallel(self, run_id, job, plan, results, breaker, demoted, notes, workers, plan_source)
            for subtask in plan if workers <= 1 or len(plan) <= 1 else ():
                if self._before_subtask(run_id, plan, plan_source, subtask, results):
                    continue
                self._run_subtask(run_id, job, subtask, results, breaker, demoted, notes)
                if results[subtask.id].status in ("truncated", "step_limit"):
                    notes.append(f"subtask {subtask.id}: {results[subtask.id].error}")
                self._finish_subtask(run_id, results[subtask.id])
        except BudgetExceeded as exc:
            stop_reason = "budget_exhausted"
            self._audit(run_id, "budget_tripped", reason=str(exc), spent_usd=breaker.spent_usd)
        except IterationLimitReached as exc:
            stop_reason = "iteration_cap"
            self._audit(run_id, "iteration_cap_reached", reason=str(exc), iterations=breaker.iterations)
        except KeyboardInterrupt:  # Ctrl-C: stop like a budget stop, so the run is recorded and can be resumed
            stop_reason = "interrupted"
            notes.append("interrupted by the user; earnedroute resume continues the run")
            self._audit(run_id, "run_interrupted", reason="interrupted by the user (SIGINT)",
                        spent_usd=breaker.spent_usd)
        except PlanNotReady as exc:
            stop_reason = "plan_not_ready"
            notes.append(str(exc))
        except PlanningError as exc:
            stop_reason = "planning_failed"
            notes.append(str(exc))
            self._audit(run_id, "planning_failed", PLAN_SUBTASK_ID, reason=str(exc))

        if breaker.overrun_usd > 0:
            # The cap is checked before each call from an estimate; the last call can overshoot it.
            if stop_reason is None and any(r.status == "not_run" for r in results.values()):
                stop_reason = "budget_exhausted"
            notes.append(f"spent {breaker.spent_usd:.6f} USD, {breaker.overrun_usd:.6f} USD over the budget of "
                         f"{budget:.6f} USD: a call cost more than its pre-call estimate; no further calls were made")
            self._audit(run_id, "budget_overrun", overrun_usd=breaker.overrun_usd, spent_usd=breaker.spent_usd,
                        budget_usd=budget)

        if planning is not None:
            if planning.status == "running":
                planning.status = "failed" if stop_reason in ("planning_failed", "plan_not_ready") else "interrupted"
                planning.error = planning.error or stop_reason
            self.memory.record_subtask(run_id, planning.to_dict())
        if stop_reason:
            for res in results.values():
                if res.status == "running":
                    res.status = "interrupted"
                    res.error = stop_reason
                    self._finish_subtask(run_id, res)
                elif res.status == "not_run":
                    self.memory.record_subtask(run_id, res.to_dict())

        usable = [r for r in results.values() if r.status in USABLE_STATUSES]
        if results and len(usable) == len(results):
            status = "completed"
        elif usable:
            status = "partial"
        else:
            status = "failed"
        if self.simulated:
            notes.insert(0, "mock mode: outputs, costs and latencies are simulated")
        work, self._work = self._work, None
        changes = work.summary_lines() if work is not None else []
        if work is not None:
            self._audit(run_id, "workspace_changes", files=changes, workspace=str(work.path))
        result = RunResult(
            run_id=run_id, job_name=job.name, status=status, stop_reason=stop_reason,
            subtasks=list(results.values()), budget_usd=budget, spent_usd=breaker.spent_usd,
            iterations=breaker.iterations, max_iterations=cap, simulated=self.simulated, notes=notes,
            plan_source=plan_source, planning=planning, demoted=demoted,
            workspace=None if work is None else str(work.path),
            workspace_source=None if work is None else str(work.source),
            in_place=bool(work and work.in_place), changes=changes,
            probes=[f"{r.subtask_id}/{r.probe}" for r in results.values() if r.probe],
            plan_verification=list(self._plan_checks),
        )
        self._after_run(result)
        self.memory.finish_run(run_id, status, breaker.spent_usd, breaker.iterations, stop_reason)
        self._audit(run_id, "run_finished", status=status, stop_reason=stop_reason,
                    spent_usd=breaker.spent_usd, iterations=breaker.iterations)
        return result

    # internals

    def _check_plan(self, plan: list[Subtask]) -> None:
        for subtask in plan:
            if subtask.tool is not None and subtask.tool not in self.tools:
                raise JobError(f"subtask '{subtask.id}' uses unknown tool '{subtask.tool}'")
            for check in subtask.checks:
                if check not in self.checks:
                    raise JobError(f"subtask '{subtask.id}' uses unknown check '{check}'")
            if subtask.route is not None and not self.roster.has(subtask.route):
                raise JobError(f"subtask '{subtask.id}' names unknown route '{subtask.route}'")

    def _audit(self, run_id: str, event: str, subtask_id: str | None = None, **data: Any) -> None:
        self.memory.audit(run_id, event, subtask_id, **data)

    def _emit(self, kind: str, **data: Any) -> None:
        """Live progress for workspace runs (the CLI prints these). Single-call runs stay quiet."""
        if self.on_event is not None and self._work is not None:
            self.on_event(kind, data)

    def _finish_subtask(self, run_id: str, res: SubtaskResult) -> None:
        try:
            self.lessons.after_subtask(run_id, res, lambda prompt: self._phrase_lesson(run_id, res, prompt))
        except Exception as exc:  # a lesson is optional; the subtask record and run state are not
            self._audit(run_id, "lesson_hook_failed", res.subtask_id, error=f"{type(exc).__name__}: {exc}")
        self.memory.record_subtask(run_id, res.to_dict())
        self._save_subtask_state(run_id, res)
        self._audit(run_id, "subtask_finished", res.subtask_id, status=res.status, route=res.route,
                    reviewer=res.reviewer, review_status=res.review_status, grades=res.grades or None,
                    cost_usd=res.cost_usd, error=res.error)

    def _known_secrets(self) -> list[str]:
        """Key values from the environment that lesson text must never hold."""
        import os

        from .proxy import secret_values

        return secret_values(self.roster, os.environ)

    def _phrase_lesson(self, run_id: str, res: SubtaskResult, prompt: str) -> str | None:
        """One short call on the orchestrator route to phrase a lesson (lessons.extract: model)."""
        route = self.selector.orchestrator()
        if route is None or self._breaker is None:
            return None
        try:
            outcome = self._call(run_id, res.subtask_id, "lesson", [route], prompt, EXTRACT_MAX_TOKENS,
                                 self._breaker, res)
        except (AllModelsFailed, BudgetExceeded, IterationLimitReached) as exc:
            self._audit(run_id, "lesson_phrasing_failed", res.subtask_id, route=route.name, reason=str(exc))
            return None
        return outcome.response.text

    @staticmethod
    def _context(subtask: Subtask, results: Mapping[str, SubtaskResult], documents: tuple[Document, ...]) -> str:
        parts = []
        if documents and not subtask.depends_on:
            docs = "\n\n".join(f"[{d.name}]\n{d.content[:DOCUMENT_CONTEXT_CHARS]}" for d in documents)
            parts.append("Input documents:\n" + docs)
        if subtask.depends_on:
            parts.append(
                "Context from earlier steps:\n"
                + "\n\n".join(f"[{dep}]\n{results[dep].output}" for dep in subtask.depends_on)
            )
        return "".join("\n\n" + p for p in parts)

    def _orchestrator_plan(self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult,
                           notes: list[str] | None = None) -> list[Subtask]:
        res.status = "running"
        route = self.selector.orchestrator()
        if route is None:
            raise PlanningError("no orchestrator route is available (set 'orchestrator' in the roster and "
                                "configure its provider), or declare the subtasks in the job file")
        res.route = route.name
        res.assigned_by = "roster_orchestrator"

        def complete(prompt: str) -> str:
            self._audit(run_id, "routed", PLAN_SUBTASK_ID, purpose="assign", route=route.name)
            try:
                outcome, limit = self._call_untruncated(run_id, PLAN_SUBTASK_ID, "assign", [route], prompt,
                                                        PLAN_MAX_TOKENS, breaker, res)
            except AllModelsFailed as exc:
                raise PlanningError(f"orchestrator call failed: {exc}") from exc
            if outcome.response.truncated:
                raise PlanningError(f"orchestrator plan was cut off at max_tokens={limit}")
            return outcome.response.text

        def rejected(attempt: int, error: str, reply: str) -> None:
            self._audit(run_id, "plan_rejected", PLAN_SUBTASK_ID, attempt=attempt, error=error, reply=reply[:500])

        listing = workspace_listing(self._work.path) if self._work is not None else None
        planner = AssignmentPlanner(complete, self.selector, max_subtasks=self.max_plan_subtasks,
                                    on_rejected=rejected, allowed_actions=self.gate.policy.actions,
                                    workspace_listing=listing, ask_risk=self.roles.risk.configured)
        res.lessons, planner.notes = self.lessons.for_planner(run_id, PLAN_SUBTASK_ID)
        plan = planner.plan(job)
        if self.roles.plan_verifier.enabled:
            self._audit_plan(run_id, "plan_proposed", route, plan)
            plan = self._verify_plan(run_id, job, breaker, res, planner, plan, route,
                                     notes if notes is not None else [])
        res.status = "done"
        res.output = json.dumps([s.id for s in plan])
        self._audit(run_id, "plan_accepted", PLAN_SUBTASK_ID, orchestrator=route.name, subtasks=[
            {"id": s.id, "task_type": s.task_type, "route": s.route, "depends_on": list(s.depends_on),
             "action": s.action, "mode": s.mode, "goal": s.prompt[:300] if s.mode else None,
             "done_criteria": list(s.done_criteria) or None} for s in plan
        ])
        for s in plan:
            self._emit("planned", subtask_id=s.id, task_type=s.task_type, route=s.route, mode=s.mode,
                       goal=s.prompt, done_criteria=list(s.done_criteria), reason=s.reason)
        return plan

    def _fallback_plan(self, run_id: str, job: Job, planning: SubtaskResult, exc: PlanningError,
                       notes: list[str]) -> list[Subtask]:
        """Run the goal as one subtask on the deterministic roster choice when planning fails.

        Raises PlanningError again only when no route at all can take the fallback task type.
        """
        task_type = job.task_type or FALLBACK_TASK_TYPE
        try:
            route, _ = self.selector.choose(task_type)
        except NoRouteError as no_route:
            raise PlanningError(f"{exc}; no fallback route either: {no_route}") from exc
        planning.status = "failed"
        planning.error = str(exc)
        notes.append(f"the orchestrator plan fell back to one '{task_type}' subtask on {route.name}: {exc}")
        self._audit(run_id, "plan_fallback", PLAN_SUBTASK_ID, reason=str(exc), task_type=task_type,
                    route=route.name)
        done = (f"The goal is met: {' '.join(job.goal.split())}",) if self._work is not None else ()
        return [Subtask(id=FALLBACK_SUBTASK_ID, prompt=job.goal, task_type=task_type, done_criteria=done,
                        reason="orchestrator plan unavailable; deterministic roster choice")]

    def _assign(self, run_id: str, subtask: Subtask, res: SubtaskResult, from_orchestrator: bool,
                documents: tuple[Document, ...] = ()) -> Route:
        """Pick the producing route and log the reason for the assignment."""
        route: Route | None = None
        agent = self._work is not None and subtask.effective_mode(True) == AGENT_MODE
        doc_chars = sum(len(d.content) for d in documents) if not subtask.depends_on else 0
        difficulty = estimate_subtask(subtask, document_chars=doc_chars, agent=agent)
        res.difficulty = difficulty.bucket
        evidence: list[dict[str, Any]] = []
        if subtask.route is not None:
            problems = self.selector.assignment_errors(subtask.task_type, subtask.route)
            if not problems:
                route = self.roster.get(subtask.route)
                res.assigned_by = "orchestrator" if from_orchestrator else "declared"
                res.reason = subtask.reason or "route named in the job file"
            else:
                self._audit(run_id, "assignment_overridden", subtask.id, requested=subtask.route,
                            problems=problems)
        if route is None:
            if subtask.task_type not in self.roster.task_types:
                self.selector.choose(subtask.task_type)  # raises NoRouteError with the usual message
            decision = self.learner.decide(
                self.selector, subtask.task_type, difficulty.bucket,
                can_probe=lambda r: self.review_enabled and bool(self.selector.reviewers(r)))
            route, res.assigned_by, res.reason = decision.route, decision.source, decision.reason
            evidence = decision.evidence
            if decision.probe:
                res.probe = route.name
        self._audit(run_id, "assigned", subtask.id, task_type=subtask.task_type, route=route.name,
                    assigned_by=res.assigned_by, reason=res.reason, difficulty=difficulty.bucket,
                    difficulty_score=difficulty.score, difficulty_signals=list(difficulty.signals),
                    probe=True if res.probe else None, evidence=evidence or None)
        return route

    def _run_subtask(
        self, run_id: str, job: Job, subtask: Subtask, results: dict[str, SubtaskResult],
        breaker: BudgetBreaker, demoted: list[str], notes: list[str] | None = None,
    ) -> None:
        res = results[subtask.id]
        unmet = [d for d in subtask.depends_on if results[d].status not in USABLE_STATUSES]
        if unmet:
            res.status = "skipped"
            res.error = f"dependencies not satisfied: {', '.join(unmet)}"
            return

        inputs = {dep: results[dep].output for dep in subtask.depends_on}
        action = ProposedAction(
            subtask.action, subtask.id, {"prompt": subtask.prompt, **subtask.payload},
            description=f"{subtask.tool or subtask.task_type} step '{subtask.id}'", inputs=inputs,
        )
        gate = self.gate.review(action)
        res.approval_status = gate.status
        self._audit(run_id, "approval", subtask.id, action=subtask.action, status=gate.status,
                    note=gate.note, payload=gate.payload if gate.status == "edited" else None)
        if not gate.allowed:
            res.status = gate.status
            res.error = gate.note or None
            return

        res.status = "running"
        if subtask.tool is not None:
            self._run_tool(run_id, job, subtask, gate.payload, inputs, res)
            return
        self._assess_risk(run_id, subtask, res, job.subtasks == (), str(gate.payload.get("prompt", subtask.prompt)))
        try:
            route = self._assign(run_id, subtask, res, from_orchestrator=job.subtasks == (),
                                 documents=job.documents)
        except NoRouteError as exc:
            res.status = "failed"
            res.error = str(exc)
            self._audit(run_id, "no_route", subtask.id, reason=str(exc))
            return
        attempt: Callable[..., str | None]
        res.lessons, lesson_notes = self.lessons.for_subtask(run_id, subtask.id, subtask.task_type, route.name)
        if self._work is not None and subtask.effective_mode(True) == AGENT_MODE:
            res.mode = AGENT_MODE
            brief = self._brief(subtask, str(gate.payload.get("prompt", subtask.prompt)), results, job.documents)
            if lesson_notes:
                brief = Brief(brief.goal, brief.context, brief.done_criteria, notes=lesson_notes)
            res.goal = brief.goal

            def attempt(target: Route, final: bool = False) -> str | None:
                return self._agent_attempt(run_id, subtask, target, brief, res, breaker, demoted=demoted,
                                           final=final)
        else:
            task_prompt = str(gate.payload.get("prompt", subtask.prompt)) + self._context(
                subtask, results, job.documents
            )
            res.goal = " ".join(str(gate.payload.get("prompt", subtask.prompt)).split())[:200]

            def attempt(target: Route, final: bool = False) -> str | None:
                return self._attempt(run_id, subtask, target, task_prompt, res, breaker, demoted=demoted,
                                     final=final, notes=lesson_notes)
        self._emit("subtask_started", subtask_id=subtask.id, task_type=subtask.task_type, route=route.name,
                   mode=res.mode, goal=res.goal, reason=res.reason)

        verdict = attempt(route)
        tried = [route.name]
        steps = 0
        while verdict in (BAD, TRUNCATED_NEXT):
            # After a same-tier failover the failed output came from res.route, not the assigned route.
            failed = self.roster.get(res.route or tried[-1])
            if verdict == BAD:
                self._grade(run_id, failed, subtask, res, BAD, demoted)
            if not self.escalation_enabled:
                return
            target = self.selector.escalation(failed, subtask.task_type, exclude=[failed.name, *tried])
            if target is None:
                self._audit(run_id, "escalation_unavailable", subtask.id, route=failed.name)
                return
            steps += 1
            tried += [failed.name, target.name]
            res.escalated_from = failed.name
            self._audit(run_id, "escalated", subtask.id, from_route=failed.name, to_route=target.name,
                        reason=f"{failed.name} failed verification for {subtask.task_type}" if verdict == BAD
                        else f"{failed.name} reply cut off at the output limit")
            self._emit("escalated", subtask_id=subtask.id, from_route=failed.name, to_route=target.name)
            # The last allowed step records its own grade; an earlier one is graded here if it fails.
            final = steps >= self.max_escalations or self.selector.escalation(
                target, subtask.task_type, exclude=tried) is None
            verdict = attempt(target, final=final)
            if final:
                return

    def _attempt(
        self, run_id: str, subtask: Subtask, route: Route, task_prompt: str, res: SubtaskResult,
        breaker: BudgetBreaker, *, demoted: list[str] | None = None, final: bool = False, notes: str = "",
    ) -> str | None:
        """Produce and verify on one route with up to max_revisions fix rounds.

        Returns the grade (good, ok, bad) or None when the output could not be
        verified. The grade of a non-final attempt is recorded by the caller,
        because a bad grade there also means escalation.
        """
        chain = [route] + [r for r in self.selector.candidates(subtask.task_type, exclude=[route.name])
                           if r.tier == route.tier][:1]  # one same-tier failover for transport errors
        res.route = route.name
        res.reviewer, res.review_status, res.review_notes = None, "not_reviewed", ""
        res.security_reviewer, res.security_status, res.security_notes = None, "not_run", ""
        worker_prompt = f"{task_prompt}\n\n{notes}" if notes else task_prompt  # approved lessons, worker only
        prompt = worker_prompt
        grade: str | None = BAD
        for revision in range(self.max_revisions + 1):
            self._audit(run_id, "routed", subtask.id, revision=revision, chain=[r.name for r in chain])
            try:
                outcome, limit = self._call_untruncated(run_id, subtask.id, "produce", chain, prompt,
                                                        subtask.max_tokens, breaker, res)
            except AllModelsFailed as exc:
                res.status = "failed"
                res.error = str(exc)
                grade = BAD
                break
            producer = outcome.route
            res.route = producer.name
            res.output = outcome.response.text
            res.error = None
            if outcome.response.truncated:
                # Not reviewed, not graded, not escalated: the limit was too small, not the route too weak.
                res.status = "truncated"
                res.review_status, res.review_notes = "not_reviewed", ""
                res.error = (f"output cut off at max_tokens={limit} on {producer.name}; raise max_tokens for "
                             f"this subtask (or max_output_tokens in policy.yaml) and run again")
                grade = None
                break
            passed = self._verify(run_id, subtask, producer, task_prompt, res, breaker)
            if passed is None:
                res.status = "unreviewed"
                grade = None
                break
            if passed:
                res.status = "done"
                grade = GOOD if revision == 0 else OK
                break
            res.status = "review_failed"
            if revision == self.max_revisions:
                grade = BAD
                break
            prompt = build_revision_prompt(worker_prompt, res.review_notes)
            self._audit(run_id, "revision", subtask.id, route=producer.name, notes=res.review_notes)
        if final and grade is not None:
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        elif grade in (GOOD, OK):
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        return grade

    def _grade(self, run_id: str, route: Route, subtask: Subtask, res: SubtaskResult, grade: str,
               demoted: list[str]) -> None:
        res.grades[route.name] = grade
        newly = self.ledger.record(route.name, subtask.task_type, grade, run_id=run_id, subtask_id=subtask.id,
                                   difficulty=res.difficulty)
        self._audit(run_id, "ledger_outcome", subtask.id, route=route.name, task_type=subtask.task_type,
                    grade=grade, difficulty=res.difficulty, probe=True if res.probe == route.name else None)
        if newly:
            demoted.append(f"{route.name}/{subtask.task_type}")
            self._audit(run_id, "route_demoted", subtask.id, route=route.name, task_type=subtask.task_type,
                        recent=self.ledger.recent(route.name, subtask.task_type))

    def _verify(
        self, run_id: str, subtask: Subtask, producer: Route, task_prompt: str, res: SubtaskResult,
        breaker: BudgetBreaker,
    ) -> bool | None:
        """Deterministic checks first, then a cross-family review. None means not verifiable."""
        for name in subtask.checks:
            problem = self.checks[name](res.output)
            self._audit(run_id, "check", subtask.id, check=name, passed=problem is None, problem=problem)
            if problem is not None:
                res.review_status = "check_failed"
                res.review_notes = f"check {name}: {problem}"
                return False
        if not self.review_enabled:
            res.review_status = "disabled"
            return True if subtask.checks else None
        if res.review_depth == DEPTH_CHECKS:
            self._checks_only(run_id, subtask, res)
            return self._security_gate(run_id, subtask, producer, task_prompt, res.output, res, breaker,
                                       True if subtask.checks else None)
        reviewers = self._reviewer_chain(producer, res)
        if not reviewers:
            res.review_status = "no_other_family"
            res.review_notes = (f"no reviewer available from a family other than '{producer.family}'; "
                                "output was not reviewed (self-review is not used)")
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        review_prompt = build_review_prompt(task_prompt, res.output)
        try:
            outcome, limit = self._call_untruncated(run_id, subtask.id, "review", reviewers[:2], review_prompt,
                                                    self.gate.policy.review_max_tokens, breaker, res)
        except AllModelsFailed as exc:
            res.review_status = "reviewer_failed"
            res.review_notes = f"all reviewer candidates failed: {exc}"
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        if outcome.response.truncated:
            # A cut-off verdict is no verdict: the output counts as unreviewed, not as failed.
            res.reviewer = outcome.route.name
            res.review_status = "reviewer_truncated"
            res.review_notes = f"the review reply was cut off at max_tokens={limit}; output was not reviewed"
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        verdict = parse_verdict(outcome.response.text)
        res.reviewer = outcome.route.name
        res.review_status = "passed" if verdict.passed else "failed"
        res.review_notes = verdict.notes
        self._audit(run_id, "review", subtask.id, reviewer=outcome.route.name,
                    reviewer_family=outcome.route.family, producer_family=producer.family,
                    verdict=res.review_status, notes=verdict.notes)
        return self._security_gate(run_id, subtask, producer, task_prompt, res.output, res, breaker, verdict.passed)

    # agent subtasks

    def _brief(self, subtask: Subtask, goal: str, results: Mapping[str, SubtaskResult],
               documents: tuple[Document, ...]) -> Brief:
        """The worker's brief: the plan's goal and context plus bounded results of earlier subtasks."""
        parts = [subtask.context.strip()] if subtask.context.strip() else []
        if documents and not subtask.depends_on:
            parts.append("Input documents:\n" + "\n\n".join(
                f"[{d.name}]\n{d.content[:DOCUMENT_CONTEXT_CHARS]}" for d in documents))
        earlier = []
        for res in results.values():
            if res.subtask_id == subtask.id or res.status not in USABLE_STATUSES:
                continue
            files = ", ".join(res.files_changed[:PRIOR_FILES]) or "none"
            if len(res.files_changed) > PRIOR_FILES:
                files += f" and {len(res.files_changed) - PRIOR_FILES} more"
            earlier.append(f"[{res.subtask_id}] {res.mode} step, {res.status}\nFiles changed: {files}\n"
                           f"Report: {res.output[:PRIOR_REPORT_CHARS]}")
        if earlier:
            block = "\n\n".join(earlier)
            if len(block) > PRIOR_CONTEXT_CHARS:
                block = block[:PRIOR_CONTEXT_CHARS] + "\n[earlier results cut here]"
            parts.append("Results of earlier subtasks (their changes are in the workspace):\n" + block)
        return Brief(goal=goal, context="\n\n".join(parts), done_criteria=subtask.done_criteria)

    def _agent_events(self, subtask_id: str, role: str) -> Callable[[str, dict[str, Any]], None]:
        pending: dict[str, Any] = {}

        def on_event(kind: str, data: dict[str, Any]) -> None:
            if kind == "tool_call":
                pending.update(data)
            elif kind == "tool_result":
                text = str(data.get("text", ""))
                lines = [ln for ln in text.splitlines() if ln.strip()]
                head = lines[1] if lines and lines[0].startswith("$ ") and len(lines) > 1 else (lines or [""])[0]
                self._emit("tool", subtask_id=subtask_id, role=role, step=data.get("step"),
                           name=data.get("name"), arguments=pending.get("arguments", {}), ok=data.get("ok"),
                           result=head[:120])
        return on_event

    @staticmethod
    def _absorb(res: SubtaskResult, result: AgentResult, worker: bool) -> None:
        res.cost_usd += result.cost_usd
        res.calls += result.model_calls
        if worker:
            res.steps += result.steps
            res.tool_calls += len(result.tool_calls)
            res.output = result.report
            res.files_changed = sorted(set(res.files_changed) | set(result.files_changed.all))

    @staticmethod
    def _raise_on_limits(result: AgentResult) -> None:
        if result.status == BUDGET_EXHAUSTED:
            raise BudgetExceeded(result.error or "budget exhausted during an agent subtask")
        if result.status == ITERATION_LIMIT:
            raise IterationLimitReached(result.error or "iteration cap reached during an agent subtask")

    def _agent_attempt(
        self, run_id: str, subtask: Subtask, route: Route, brief: Brief, res: SubtaskResult,
        breaker: BudgetBreaker, *, demoted: list[str] | None = None, final: bool = False,
    ) -> str | None:
        """Agent version of _attempt: work, review in a throwaway copy, one revision in the same folder."""
        assert self._work is not None
        chain = [route] + [r for r in self.selector.candidates(subtask.task_type, exclude=[route.name])
                           if r.tier == route.tier][:1]
        res.route = route.name
        res.reviewer, res.review_status, res.review_notes, res.review_criteria = None, "not_reviewed", "", []
        res.security_reviewer, res.security_status, res.security_notes = None, "not_run", ""
        current = brief
        grade: str | None = BAD
        for revision in range(self.max_revisions + 1):
            self._audit(run_id, "routed", subtask.id, revision=revision, chain=[r.name for r in chain],
                        mode=AGENT_MODE)
            if revision:
                self._emit("revision", subtask_id=subtask.id, route=res.route, revision=revision)
            toolset = build_toolset(self._work.path, commands=self.gate.policy.commands, gate=self.gate,
                                    subtask_id=subtask.id)
            result = self.agent_runner.run(chain, current, toolset, breaker, run_id=run_id, subtask_id=subtask.id,
                                           limits=self.gate.policy.agent,
                                           on_event=self._agent_events(subtask.id, "worker"))
            self._absorb(res, result, worker=True)
            self._raise_on_limits(result)
            res.route = result.route or res.route
            producer = self.roster.get(res.route)
            res.error = None
            if result.status == TRUNCATED:
                res.status = "truncated"
                res.error = (f"agent reply cut off at the output limit on {producer.name}; raise agent.max_tokens "
                             "in policy.yaml and run again (not graded)")
                grade = None
                if self.gate.policy.agent.escalate_on_truncation and self.escalation_enabled:
                    # Not graded: a cut-off reply says nothing about quality. The caller tries the next route.
                    self._audit(run_id, "truncation_escalation", subtask.id, route=producer.name)
                    grade = TRUNCATED_NEXT
                break
            if result.status == STEP_LIMIT:
                res.status = "step_limit"
                res.error = (f"{result.error} on {producer.name}; raise agent.max_steps in policy.yaml or split the "
                             "task (not graded: a limit was reached, not a quality problem shown)")
                grade = None
                break
            if result.status != COMPLETED:
                res.status = "failed"
                res.error = result.error
                grade = BAD
                break
            self._emit("worker_report", subtask_id=subtask.id, route=producer.name, report=result.report,
                       files=list(result.files_changed.all))
            self._raise_risk_for_files(run_id, subtask, res)
            passed = self._agent_review(run_id, subtask, producer, brief, res, breaker)
            if passed is None:
                res.status = "unreviewed"
                grade = None
                break
            if passed:
                res.status = "done"
                grade = GOOD if revision == 0 else OK
                break
            res.status = "review_failed"
            if revision == self.max_revisions:
                grade = BAD
                break
            current = Brief(brief.goal, build_agent_revision_context(brief.context, res.review_notes),
                            brief.done_criteria, notes=brief.notes)
            self._audit(run_id, "revision", subtask.id, route=producer.name, notes=res.review_notes)
        if grade not in (None, TRUNCATED_NEXT) and (final or grade in (GOOD, OK)):
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        return grade

    def _agent_review(
        self, run_id: str, subtask: Subtask, producer: Route, brief: Brief, res: SubtaskResult,
        breaker: BudgetBreaker,
    ) -> bool | None:
        """A reviewer agent from another family checks the work in its own throwaway copy.

        Returns None (unreviewed) when no reviewer is available, the reviewer
        stops early, or its verdict cannot be parsed.
        """
        assert self._work is not None
        if not self.review_enabled:
            res.review_status = "disabled"
            return None
        if res.review_depth == DEPTH_CHECKS:
            self._checks_only(run_id, subtask, res)
            return self._security_gate(run_id, subtask, producer, brief.render(), self._agent_material(res), res,
                                       breaker, None)
        reviewers = self._reviewer_chain(producer, res)
        if not reviewers:
            res.review_status = "no_other_family"
            res.review_notes = (f"no reviewer available from a family other than '{producer.family}'; "
                                "the work was not reviewed (self-review is not used)")
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        criteria = brief.done_criteria or (f"The goal is met: {' '.join(brief.goal.split())}",)
        context = build_agent_review_context(Brief(brief.goal, brief.context, criteria).render(), res.output,
                                             res.files_changed)
        if subtask.reviewer_files:
            context += ("\n\nReviewer-only files, present in your copy and never shown to the worker: "
                        f"{', '.join(sorted(subtask.reviewer_files))}. Where the worker had a file at the same "
                        "path, yours replaces it in your copy.")
        review_brief = Brief(
            goal=AGENT_REVIEW_GOAL,
            context=context,
            done_criteria=criteria, closing=REVIEW_CLOSING,
        )
        result, verdict = self._run_review(run_id, subtask, reviewers, review_brief, criteria, res, breaker)
        if verdict is None:
            return None
        if verdict.passed and self.gate.policy.review.require_receipt and not self._has_pass_receipt(run_id, res,
                                                                                                    criteria):
            # A pass with no passing check behind it is a claim. Ask once more for the checks themselves.
            commands = self._criterion_commands(criteria)
            self._audit(run_id, "review_without_receipt", subtask.id, reviewer=res.reviewer, attempt=1,
                        action="asked again", commands=commands)
            first_checks = list(res.checks)
            recheck = dataclasses.replace(review_brief,
                                          context=build_receipt_recheck_context(review_brief.context, commands))
            result, verdict = self._run_review(run_id, subtask, reviewers, recheck, criteria, res, breaker)
            res.checks = first_checks + list(res.checks)
            if verdict is None:
                return None
            if verdict.passed and not self._has_pass_receipt(run_id, res, criteria):
                res.review_status = "no_receipt"
                res.review_notes = ("the reviewer passed the work twice without a check that passed on these "
                                    "files (review.require_receipt); not reviewed, and the worker's route is not "
                                    "graded for the reviewer's omission")
                self._audit(run_id, "review_without_receipt", subtask.id, reviewer=res.reviewer, attempt=2,
                            action="unreviewed", commands=commands)
                self._emit("verdict", subtask_id=subtask.id, reviewer=res.reviewer, status=res.review_status,
                           criteria=[], findings=[res.review_notes])
                return None
        reviewer = self.roster.get(res.reviewer)
        res.review_status = "passed" if verdict.passed else "failed"
        res.review_notes = verdict.notes()
        res.review_criteria = [asdict(c) for c in verdict.criteria]
        self._audit(run_id, "review", subtask.id, mode=AGENT_MODE, reviewer=reviewer.name,
                    reviewer_family=reviewer.family, producer_family=producer.family, verdict=res.review_status,
                    criteria=res.review_criteria, findings=list(verdict.findings), steps=result.steps)
        self._emit("verdict", subtask_id=subtask.id, reviewer=reviewer.name, status=res.review_status,
                   criteria=res.review_criteria, findings=list(verdict.findings))
        return self._security_gate(run_id, subtask, producer, brief.render(), self._agent_material(res), res,
                                   breaker, verdict.passed)

    def _run_review(
        self, run_id: str, subtask: Subtask, reviewers: list[Route], review_brief: Brief,
        criteria: tuple[str, ...], res: SubtaskResult, breaker: BudgetBreaker,
    ) -> tuple[AgentResult, AgentVerdict | None]:
        """One reviewer agent run in a throwaway copy. The verdict is None when the work stays unreviewed."""
        assert self._work is not None
        before = tracked_snapshot(self._work.path)
        pending: list[PendingCheck] = []
        # Reviewer-only files go into the throwaway copy; receipts count the worker's version of those paths.
        replace = path_digests(self._work.path, subtask.reviewer_files) if subtask.reviewer_files else None
        with throwaway_copy(self._work.path, overlay=subtask.reviewer_files) as copy:
            toolset = self._review_toolset(build_toolset(copy, commands=self.gate.policy.commands, gate=self.gate,
                                                         subtask_id=subtask.id, read_only=True), copy, pending,
                                           replace)
            result = self.review_runner.run(reviewers[:2], review_brief, toolset, breaker, run_id=run_id,
                                            subtask_id=subtask.id, limits=self.gate.policy.agent,
                                            on_event=self._agent_events(subtask.id, "reviewer"))
        if tracked_snapshot(self._work.path) != before:
            # Only possible if a command wrote outside its own folder by absolute path.
            self._audit(run_id, "reviewer_touched_workspace", subtask.id)
        self._absorb(res, result, worker=False)
        self._raise_on_limits(result)
        res.reviewer = result.route or reviewers[0].name
        no_evidence = self._review_evidence(run_id, subtask.id, res.reviewer, pending, res)
        if result.status != COMPLETED:
            res.review_status = {TRUNCATED: "reviewer_truncated", STEP_LIMIT: "reviewer_step_limit"}.get(
                result.status, "reviewer_failed")
            res.review_notes = f"the reviewer agent stopped early ({result.status}: {result.error}); not reviewed"
            self._audit(run_id, "review_skipped", subtask.id, reviewer=res.reviewer, reason=res.review_notes)
            self._emit("verdict", subtask_id=subtask.id, reviewer=res.reviewer, status=res.review_status,
                       criteria=[], findings=[res.review_notes])
            return result, None
        verdict = parse_agent_verdict(result.report, criteria)
        if not verdict.parsed:
            res.review_status = "unparseable_verdict"
            res.review_notes = f"the reviewer's verdict could not be parsed ({verdict.error}); not reviewed"
            self._audit(run_id, "review_skipped", subtask.id, reviewer=res.reviewer, reason=res.review_notes,
                        reply=result.report[:500])
            self._emit("verdict", subtask_id=subtask.id, reviewer=res.reviewer, status=res.review_status,
                       criteria=[], findings=[res.review_notes])
            return result, None
        if no_evidence is not None:
            # None of the reviewer's commands ran: no evidence either way, so no grade (blocked or not_executed).
            res.review_status = no_evidence
            res.review_notes = "the reviewer's checks could not run: " + "; ".join(
                c["reason"] for c in res.checks if c["reason"])
            self._audit(run_id, "review_skipped", subtask.id, reviewer=res.reviewer, reason=res.review_notes,
                        check_state=no_evidence)
            self._emit("verdict", subtask_id=subtask.id, reviewer=res.reviewer, status=res.review_status,
                       criteria=[], findings=[res.review_notes])
            return result, None
        return result, verdict

    @staticmethod
    def _criterion_commands(criteria: tuple[str, ...]) -> list[str]:
        return [c for c in (quoted_criterion_command(text) for text in criteria) if c]

    def _has_pass_receipt(self, run_id: str, res: SubtaskResult, criteria: tuple[str, ...]) -> bool:
        """True when this review left a valid (intact, not stale) passing receipt on the reviewed files.

        When done criteria are written as "`cmd` exits 0", the passing receipt must be for one of those commands
        (spacing aside; extra arguments after it are allowed). Otherwise any passing check counts.
        """
        assert self._work is not None
        ids = {c.get("receipt_id") for c in res.checks if c.get("state") == PASSED}
        if not ids:
            return False
        wanted = {" ".join(c.split()) for c in self._criterion_commands(criteria)}
        for entry in self.receipt_store.verify(run_id, self._work.path):
            if entry["receipt_id"] not in ids or entry["status"] != VALID or entry["state"] != PASSED:
                continue
            command = " ".join(str(entry["command"]).split())
            if not wanted or any(command == w or command.startswith(w + " ") for w in wanted):
                return True
        return False

    # role detail: effort, risk, review depth, security review, plan verification

    def _effort(self, role: str, route: Route) -> str | None:
        return effort_for(role, route.effort, self.roles.effort)

    def _role_route(self, role: str) -> Route | None:
        name = self.roster.roles.get(role)
        if name is None:
            return None
        route = self.roster.get(name)
        return route if self.selector.usable(route) else None

    def _assess_risk(self, run_id: str, subtask: Subtask, res: SubtaskResult, from_orchestrator: bool,
                     prompt: str) -> None:
        """Set the subtask's risk level, review depth and security flag; record why."""
        policy = self.roles.risk
        found = assess_risk(
            declared=subtask.risk, from_orchestrator=from_orchestrator, security=subtask.security,
            action=subtask.action, needs_approval=self.gate.policy.mode_for(subtask.action) == NEEDS_APPROVAL,
            workspace=self._work is not None, texts=(prompt, subtask.context, *subtask.done_criteria), policy=policy,
        )
        res.risk, res.risk_source, res.risk_reason = found.level, found.source, found.reason
        res.review_depth = policy.depth(found.level)
        res.security = found.security
        self._audit(run_id, "risk_assessed", subtask.id, risk=found.level, source=found.source, reason=found.reason,
                    review_depth=res.review_depth, security=found.security, security_reason=found.security_reason)

    def _raise_risk_for_files(self, run_id: str, subtask: Subtask, res: SubtaskResult) -> None:
        """An agent that changed a high-risk path raises the subtask to high risk before review."""
        hits = self.roles.risk.matching(res.files_changed) if self.roles.risk.high_paths else []
        if not hits:
            return
        before = res.risk
        if RISK_ORDER.get(res.risk or "low", 0) < RISK_ORDER["high"]:
            res.risk, res.risk_source = "high", "rule_paths"
            res.risk_reason = f"the worker changed high-risk paths: {', '.join(hits[:5])}"
            res.review_depth = self.roles.risk.depth("high")
        security = res.security or subtask.security is None
        if res.risk != before or security != res.security:
            res.security = security
            self._audit(run_id, "risk_raised", subtask.id, risk=res.risk, previous=before, reason=res.risk_reason,
                        review_depth=res.review_depth, security=res.security, files=hits[:20])

    def _reviewer_chain(self, producer: Route, res: SubtaskResult) -> list[Route]:
        reviewers = self.selector.reviewers(producer)
        if res.review_depth == DEPTH_THOROUGH:
            reviewers = sorted(reviewers, key=lambda r: -r.tier)  # stable: same tier keeps preference order
        return reviewers

    def _checks_only(self, run_id: str, subtask: Subtask, res: SubtaskResult) -> None:
        res.review_status = "checks_only"
        res.review_notes = (f"risk {res.risk}: review depth '{DEPTH_CHECKS}', deterministic checks only, "
                            "no model review")
        self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes, risk=res.risk)

    def _agent_material(self, res: SubtaskResult) -> str:
        """The worker's report and the current text of the files it changed, bounded."""
        parts = [f"Worker report:\n{res.output}"]
        if self._work is not None:
            for rel in res.files_changed:
                path = self._work.path / rel
                try:
                    text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else "(deleted)"
                except OSError as exc:
                    text = f"(unreadable: {exc})"
                parts.append(f"--- {rel}\n{text[:SECURITY_REVIEW_MAX_FILE_CHARS]}")
        return "\n\n".join(parts)

    def _security_route(self, producer: Route, res: SubtaskResult) -> Route | None:
        """The roster's security reviewer, else a review route from another family, preferring a second reviewer."""
        mapped = self._role_route("security_reviewer")
        if mapped is not None:
            return mapped if mapped.family != producer.family else None
        options = self.selector.reviewers(producer)
        others = [r for r in options if r.name != res.reviewer]
        return (others or options or [None])[0]

    def _security_gate(self, run_id: str, subtask: Subtask, producer: Route, task: str, material: str,
                       res: SubtaskResult, breaker: BudgetBreaker, passed: bool | None) -> bool | None:
        """Run the security reviewer after the normal review for security-relevant subtasks.

        A failed normal review is returned as is (the revision comes first). A
        security rejection is a review rejection: revision, then escalation. With
        no security reviewer, or no usable verdict, the work counts as unreviewed.
        """
        if not res.security or passed is False:
            return passed
        route = self._security_route(producer, res)
        if route is None:
            res.security_status = "no_route"
            res.security_notes = f"no security reviewer from a family other than '{producer.family}'"
            self._audit(run_id, "security_review_skipped", subtask.id, reason=res.security_notes)
            return None
        res.security_reviewer = route.name
        try:
            outcome, limit = self._call_untruncated(
                run_id, subtask.id, "security_review", [route], build_security_review_prompt(task, material),
                self.gate.policy.review_max_tokens, breaker, res, system=SECURITY_REVIEW_SYSTEM_PROMPT)
        except AllModelsFailed as exc:
            res.security_status, res.security_notes = "reviewer_failed", f"security reviewer failed: {exc}"
            self._audit(run_id, "security_review_skipped", subtask.id, reason=res.security_notes)
            return None
        if outcome.response.truncated:
            res.security_status = "reviewer_truncated"
            res.security_notes = f"the security review was cut off at max_tokens={limit}"
            self._audit(run_id, "security_review_skipped", subtask.id, reason=res.security_notes)
            return None
        verdict = parse_verdict(outcome.response.text)
        res.security_status = "passed" if verdict.passed else "failed"
        res.security_notes = verdict.notes
        self._audit(run_id, "security_review", subtask.id, reviewer=route.name, reviewer_family=route.family,
                    producer_family=producer.family, verdict=res.security_status, notes=verdict.notes,
                    risk=res.risk)
        if verdict.passed:
            return passed
        res.review_status = "security_failed"
        res.review_notes = f"Security review: {verdict.notes}"
        return False

    def _audit_plan(self, run_id: str, event: str, route: Route, plan: list[Subtask]) -> None:
        self._audit(run_id, event, PLAN_SUBTASK_ID, route=route.name, subtasks=self._plan_dicts(plan))

    @staticmethod
    def _plan_dicts(plan: list[Subtask]) -> list[dict[str, Any]]:
        out = []
        for st in plan:
            item: dict[str, Any] = {"id": st.id, "task_type": st.task_type, "route": st.route, "action": st.action,
                                    "depends_on": list(st.depends_on), "mode": st.mode, "goal": st.prompt}
            if st.context:
                item["context"] = st.context
            if st.done_criteria:
                item["done_criteria"] = list(st.done_criteria)
            if st.risk is not None:
                item["risk"] = st.risk
            if st.security is not None:
                item["security"] = st.security
            out.append(item)
        return out

    def _plan_verifier_route(self, orchestrator: Route) -> Route | None:
        """Roster mapping first, then a review route from another family, then any other review route."""
        mapped = self._role_route("plan_verifier")
        if mapped is not None:
            return mapped
        options = [r for r in self.selector.candidates(REVIEW_TASK_TYPE) if r.name != orchestrator.name]
        other = [r for r in options if r.family != orchestrator.family]
        return (other or options or [None])[0]

    def _verify_plan(self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult,
                     planner: AssignmentPlanner, plan: list[Subtask], orchestrator: Route,
                     notes: list[str]) -> list[Subtask]:
        """READY or REVISE from a second route; one revision, one more check, then policy decides."""
        verifier = self._plan_verifier_route(orchestrator)
        if verifier is None:
            reason = "no route other than the orchestrator route can verify the plan"
            self._plan_checks.append({"status": "skipped", "reason": reason})
            self._audit(run_id, "plan_verification_skipped", PLAN_SUBTASK_ID, reason=reason)
            return plan
        for round_no in (1, 2):
            verdict = self._ask_plan_verifier(run_id, job, breaker, res, plan, verifier, orchestrator, round_no)
            if verdict is None or verdict.ready:
                return plan
            if round_no == 2:
                break
            try:
                plan = planner.plan(job, build_plan_revision_note(self._plan_dicts(plan), verdict.notes))
            except PlanningError as exc:
                self._audit(run_id, "plan_revision_failed", PLAN_SUBTASK_ID, error=str(exc))
                notes.append(f"plan revision failed ({exc}); the first plan was kept")
                break
            self._audit_plan(run_id, "plan_revised", orchestrator, plan)
        message = f"the plan verifier ({verifier.name}) still asks for changes: {verdict.notes[:300]}"
        if self.roles.plan_verifier.on_revise == "stop":
            self._audit(run_id, "plan_not_ready", PLAN_SUBTASK_ID, verifier=verifier.name, action="stop")
            raise PlanNotReady(message)
        self._audit(run_id, "plan_not_ready", PLAN_SUBTASK_ID, verifier=verifier.name, action="proceed")
        notes.append(message + "; the run went ahead (plan_verifier.on_revise: proceed)")
        return plan

    def _ask_plan_verifier(self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult,
                           plan: list[Subtask], verifier: Route, orchestrator: Route,
                           round_no: int) -> PlanVerdict | None:
        prompt = build_plan_verify_prompt(job.goal, self._plan_dicts(plan), self._work is not None)
        self._audit(run_id, "routed", PLAN_SUBTASK_ID, purpose="verify_plan", route=verifier.name)
        try:
            outcome, limit = self._call_untruncated(run_id, PLAN_SUBTASK_ID, "verify_plan", [verifier], prompt,
                                                    PLAN_VERIFY_MAX_TOKENS, breaker, res,
                                                    system=PLAN_VERIFY_SYSTEM_PROMPT)
        except AllModelsFailed as exc:
            reason = f"plan verifier failed: {exc}"
            self._plan_checks.append({"round": round_no, "verifier": verifier.name, "status": "failed",
                                      "notes": reason})
            self._audit(run_id, "plan_verification_skipped", PLAN_SUBTASK_ID, reason=reason)
            return None
        if outcome.response.truncated:
            reason = f"the plan verifier's reply was cut off at max_tokens={limit}"
            self._plan_checks.append({"round": round_no, "verifier": verifier.name, "status": "truncated",
                                      "notes": reason})
            self._audit(run_id, "plan_verification_skipped", PLAN_SUBTASK_ID, reason=reason)
            return None
        verdict = parse_plan_verdict(outcome.response.text)
        status = "ready" if verdict.ready else "revise"
        self._plan_checks.append({"round": round_no, "verifier": outcome.route.name, "status": status,
                                  "notes": verdict.notes[:1000]})
        self._audit(run_id, "plan_verdict", PLAN_SUBTASK_ID, round=round_no, verifier=outcome.route.name,
                    verifier_family=outcome.route.family, orchestrator_family=orchestrator.family,
                    verdict=status, parsed=verdict.parsed, notes=verdict.notes[:1000])
        self._emit("plan_verdict", verifier=outcome.route.name, verdict=status, round=round_no)
        return verdict

    def _run_tool(
        self, run_id: str, job: Job, subtask: Subtask, payload: dict[str, Any],
        inputs: dict[str, str], res: SubtaskResult,
    ) -> None:
        name = subtask.tool or ""
        res.route = f"tool:{name}"
        res.assigned_by = "tool"
        res.review_status = "not_applicable"
        call = ToolCall(run_id, subtask, dict(payload), dict(inputs), job.documents)
        try:
            output = self.tools[name](call)
        except Exception as exc:  # a failing tool fails its step, not the run
            res.status = "failed"
            res.error = f"tool '{name}' failed: {exc.__class__.__name__}: {exc}"
            self._audit(run_id, "tool_failed", subtask.id, tool=name, error=res.error)
            return
        if not isinstance(output, str):
            output = json.dumps(output, indent=2, sort_keys=True, default=str)
        res.output = output
        res.status = "done"
        self._audit(run_id, "tool_call", subtask.id, tool=name, output_chars=len(output),
                    output_preview=output[:300])

    def _call_untruncated(
        self, run_id: str, subtask_id: str, purpose: str, chain: list[Route], prompt: str,
        max_tokens: int, breaker: BudgetBreaker, res: SubtaskResult, system: str | None = None,
    ) -> tuple[CallOutcome, int]:
        """Call, and retry once on the same route with double the limit if the reply was cut off.

        Returns the outcome and the max_tokens it ran with. The caller checks
        `outcome.response.truncated`: true means the retry was cut off too, or
        the limit was already at the policy cap.
        """
        outcome = self._call(run_id, subtask_id, purpose, chain, prompt, max_tokens, breaker, res, system)
        if not outcome.response.truncated:
            return outcome, max_tokens
        retry_tokens = min(max_tokens * 2, self.gate.policy.max_output_tokens)
        retrying = retry_tokens > max_tokens
        self._audit(run_id, "output_truncated", subtask_id, purpose=purpose, route=outcome.route.name,
                    max_tokens=max_tokens, retry_max_tokens=retry_tokens if retrying else None)
        if not retrying:
            return outcome, max_tokens
        retried = self._call(run_id, subtask_id, purpose, [outcome.route], prompt, retry_tokens, breaker, res,
                             system)
        if retried.response.truncated:
            self._audit(run_id, "output_truncated", subtask_id, purpose=purpose, route=retried.route.name,
                        max_tokens=retry_tokens, retry_max_tokens=None)
        return retried, retry_tokens

    def _call(
        self, run_id: str, subtask_id: str, purpose: str, chain: list[Route], prompt: str,
        max_tokens: int, breaker: BudgetBreaker, res: SubtaskResult, system: str | None = None,
    ) -> CallOutcome:
        system = self.system_prompt if system is None else system
        role = PURPOSE_ROLES.get(purpose, "worker")
        est_in = estimate_tokens(prompt + system)

        def before_attempt(route: Route) -> None:
            breaker.check(route.estimate_cost(est_in, max_tokens))
            breaker.tick()
            res.calls += 1

        def build_request(route: Route) -> CompletionRequest:
            return CompletionRequest(model=route.model_id, prompt=prompt, system=system,
                                     max_tokens=max_tokens, timeout_s=route.timeout_s,
                                     effort=self._effort(role, route))

        caller = ResilientCaller(
            self.providers, self.retry, sleep=self.sleep, rate_limiters=self.rate_limiters,
            on_attempt=lambda a: self._audit(run_id, "attempt", subtask_id, purpose=purpose, **asdict(a)),
        )
        try:
            outcome = caller.call(chain, build_request, before_attempt)
        except BaseException:
            breaker.release()  # no charge follows: drop this call's budget reservation
            raise
        response = outcome.response
        cost = outcome.route.estimate_cost(response.input_tokens, response.output_tokens)
        breaker.charge(cost)
        res.cost_usd += cost
        self._audit(run_id, "model_call", subtask_id, purpose=purpose, route=outcome.route.name,
                    family=outcome.route.family, input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens, cost_usd=cost, latency_ms=response.latency_ms,
                    simulated=response.simulated, spent_usd=breaker.spent_usd)
        return outcome
