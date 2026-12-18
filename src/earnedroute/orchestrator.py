"""Wire roster, assignment, verification, ledger, budget, approval and memory together.

One subtask goes through these steps:

1. Route: the orchestrator model's assignment, a declared route, or the
   deterministic fallback (pin, then ledger, then roster default).
2. Produce on that route (with retry and failover for transport errors).
3. Verify: deterministic checks first, then a reviewer from another family.
4. One fix round on the same route if verification fails.
5. If it still fails, grade the route bad and escalate once to the next
   stronger route for the same task type.
6. Record the grade (good, ok, bad) in the outcome ledger.

A reply cut off at max_tokens is never reviewed or graded: the call is retried
once on the same route with double the limit (capped by the policy's
max_output_tokens). If it is still cut off the subtask ends as `truncated`
with no ledger entry and no escalation, because the limit was too small, not
the route too weak.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from .approval import AUTO, ApprovalCallback, ApprovalGate, Policy, ProposedAction, deny_all
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .ledger import BAD, GOOD, OK, Ledger
from .memory import Memory
from .planner import (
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
from .resilience import AllModelsFailed, CallOutcome, RateLimiter, ResilientCaller, RetryPolicy
from .review import build_review_prompt, build_revision_prompt, parse_verdict
from .roster import Roster, Route
from .selection import NoRouteError, RouteSelector, estimate_tokens

DEFAULT_BUDGET_USD = 1.0
DEFAULT_MAX_ITERATIONS = 50
REVIEW_MAX_TOKENS = 600
PLAN_MAX_TOKENS = 3000  # room for an eight subtask plan with briefs
PLAN_SUBTASK_ID = "_plan"
FALLBACK_TASK_TYPE = "reasoning"
FALLBACK_SUBTASK_ID = "goal"
DEFAULT_SYSTEM_PROMPT = "You are one step in a multi-step job. Answer the task directly and concisely."

# Statuses whose output dependents may use.
USABLE_STATUSES = frozenset({"done", "unreviewed"})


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


class Orchestrator:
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
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        tools: Mapping[str, ToolFn] | None = None,
        checks: Mapping[str, CheckFn] | None = None,
        max_plan_subtasks: int = 8,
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
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = dict(rate_limiters or {})
        self.max_revisions = max_revisions
        self.review_enabled = review_enabled
        self.escalation_enabled = escalation_enabled
        self.system_prompt = system_prompt
        self.tools = dict(tools or {})
        self.checks = dict(checks or {})
        self.max_plan_subtasks = max_plan_subtasks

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
    ) -> RunResult:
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

        self.memory.start_run(run_id, job.name, budget, mode)
        self._audit(run_id, "run_started", job=job.name, mode=mode, budget_usd=budget, max_iterations=cap,
                    plan_source=plan_source, plan=[s.id for s in plan] or None,
                    documents=[d.name for d in job.documents] or None)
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
                    plan = self._orchestrator_plan(run_id, job, breaker, planning)
                except PlanningError as exc:
                    plan = self._fallback_plan(run_id, job, planning, exc, notes)
                    plan_source = "fallback"
                results = {s.id: SubtaskResult(s.id, s.task_type) for s in plan}
            for subtask in plan:
                self._run_subtask(run_id, job, subtask, results, breaker, demoted, notes)
                if results[subtask.id].status == "truncated":
                    notes.append(f"subtask {subtask.id}: {results[subtask.id].error}")
                self._finish_subtask(run_id, results[subtask.id])
        except BudgetExceeded as exc:
            stop_reason = "budget_exhausted"
            self._audit(run_id, "budget_tripped", reason=str(exc), spent_usd=breaker.spent_usd)
        except IterationLimitReached as exc:
            stop_reason = "iteration_cap"
            self._audit(run_id, "iteration_cap_reached", reason=str(exc), iterations=breaker.iterations)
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
                planning.status = "failed" if stop_reason == "planning_failed" else "interrupted"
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
        result = RunResult(
            run_id=run_id, job_name=job.name, status=status, stop_reason=stop_reason,
            subtasks=list(results.values()), budget_usd=budget, spent_usd=breaker.spent_usd,
            iterations=breaker.iterations, max_iterations=cap, simulated=self.simulated, notes=notes,
            plan_source=plan_source, planning=planning, demoted=demoted,
        )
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

    def _finish_subtask(self, run_id: str, res: SubtaskResult) -> None:
        self.memory.record_subtask(run_id, res.to_dict())
        self._audit(run_id, "subtask_finished", res.subtask_id, status=res.status, route=res.route,
                    reviewer=res.reviewer, review_status=res.review_status, grades=res.grades or None,
                    cost_usd=res.cost_usd, error=res.error)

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

    def _orchestrator_plan(self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult) -> list[Subtask]:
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

        planner = AssignmentPlanner(complete, self.selector, max_subtasks=self.max_plan_subtasks,
                                    on_rejected=rejected, allowed_actions=self.gate.policy.actions)
        plan = planner.plan(job)
        res.status = "done"
        res.output = json.dumps([s.id for s in plan])
        self._audit(run_id, "plan_accepted", PLAN_SUBTASK_ID, orchestrator=route.name, subtasks=[
            {"id": s.id, "task_type": s.task_type, "route": s.route, "depends_on": list(s.depends_on),
             "action": s.action} for s in plan
        ])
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
        return [Subtask(id=FALLBACK_SUBTASK_ID, prompt=job.goal, task_type=task_type,
                        reason="orchestrator plan unavailable; deterministic roster choice")]

    def _assign(self, run_id: str, subtask: Subtask, res: SubtaskResult, from_orchestrator: bool) -> Route:
        """Pick the producing route and log the reason for the assignment."""
        route: Route | None = None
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
            route, source = self.selector.choose(subtask.task_type)
            res.assigned_by = source
            res.reason = {
                "pin": f"pinned to {route.name} for {subtask.task_type} in policy.yaml",
                "roster_default": f"roster default for {subtask.task_type} (fallback, tier {route.tier})",
            }.get(source, f"no usable default for {subtask.task_type}; cheapest route not demoted")
        self._audit(run_id, "assigned", subtask.id, task_type=subtask.task_type, route=route.name,
                    assigned_by=res.assigned_by, reason=res.reason)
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
        try:
            route = self._assign(run_id, subtask, res, from_orchestrator=job.subtasks == ())
        except NoRouteError as exc:
            res.status = "failed"
            res.error = str(exc)
            self._audit(run_id, "no_route", subtask.id, reason=str(exc))
            return
        task_prompt = str(gate.payload.get("prompt", subtask.prompt)) + self._context(
            subtask, results, job.documents
        )

        verdict = self._attempt(run_id, subtask, route, task_prompt, res, breaker, demoted=demoted)
        if verdict != BAD:
            return
        # After a same-tier failover the failed output came from res.route, not the assigned route.
        failed = self.roster.get(res.route or route.name)
        self._grade(run_id, failed, subtask, res, BAD, demoted)
        if not self.escalation_enabled:
            return
        target = self.selector.escalation(failed, subtask.task_type, exclude=[failed.name, route.name])
        if target is None:
            self._audit(run_id, "escalation_unavailable", subtask.id, route=failed.name)
            return
        res.escalated_from = failed.name
        self._audit(run_id, "escalated", subtask.id, from_route=failed.name, to_route=target.name,
                    reason=f"{failed.name} failed verification for {subtask.task_type}")
        self._attempt(run_id, subtask, target, task_prompt, res, breaker, demoted=demoted, final=True)

    def _attempt(
        self, run_id: str, subtask: Subtask, route: Route, task_prompt: str, res: SubtaskResult,
        breaker: BudgetBreaker, *, demoted: list[str] | None = None, final: bool = False,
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
        prompt = task_prompt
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
            prompt = build_revision_prompt(task_prompt, res.review_notes)
            self._audit(run_id, "revision", subtask.id, route=producer.name, notes=res.review_notes)
        if final and grade is not None:
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        elif grade in (GOOD, OK):
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        return grade

    def _grade(self, run_id: str, route: Route, subtask: Subtask, res: SubtaskResult, grade: str,
               demoted: list[str]) -> None:
        res.grades[route.name] = grade
        newly = self.ledger.record(route.name, subtask.task_type, grade, run_id=run_id, subtask_id=subtask.id)
        self._audit(run_id, "ledger_outcome", subtask.id, route=route.name, task_type=subtask.task_type,
                    grade=grade)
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
        reviewers = self.selector.reviewers(producer)
        if not reviewers:
            res.review_status = "no_other_family"
            res.review_notes = (f"no reviewer available from a family other than '{producer.family}'; "
                                "output was not reviewed (self-review is not used)")
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        review_prompt = build_review_prompt(task_prompt, res.output)
        try:
            outcome, limit = self._call_untruncated(run_id, subtask.id, "review", reviewers[:2], review_prompt,
                                                    REVIEW_MAX_TOKENS, breaker, res)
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
        return verdict.passed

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
        max_tokens: int, breaker: BudgetBreaker, res: SubtaskResult,
    ) -> tuple[CallOutcome, int]:
        """Call, and retry once on the same route with double the limit if the reply was cut off.

        Returns the outcome and the max_tokens it ran with. The caller checks
        `outcome.response.truncated`: true means the retry was cut off too, or
        the limit was already at the policy cap.
        """
        outcome = self._call(run_id, subtask_id, purpose, chain, prompt, max_tokens, breaker, res)
        if not outcome.response.truncated:
            return outcome, max_tokens
        retry_tokens = min(max_tokens * 2, self.gate.policy.max_output_tokens)
        retrying = retry_tokens > max_tokens
        self._audit(run_id, "output_truncated", subtask_id, purpose=purpose, route=outcome.route.name,
                    max_tokens=max_tokens, retry_max_tokens=retry_tokens if retrying else None)
        if not retrying:
            return outcome, max_tokens
        retried = self._call(run_id, subtask_id, purpose, [outcome.route], prompt, retry_tokens, breaker, res)
        if retried.response.truncated:
            self._audit(run_id, "output_truncated", subtask_id, purpose=purpose, route=retried.route.name,
                        max_tokens=retry_tokens, retry_max_tokens=None)
        return retried, retry_tokens

    def _call(
        self, run_id: str, subtask_id: str, purpose: str, chain: list[Route], prompt: str,
        max_tokens: int, breaker: BudgetBreaker, res: SubtaskResult,
    ) -> CallOutcome:
        est_in = estimate_tokens(prompt + self.system_prompt)

        def before_attempt(route: Route) -> None:
            breaker.check(route.estimate_cost(est_in, max_tokens))
            breaker.tick()
            res.calls += 1

        def build_request(route: Route) -> CompletionRequest:
            return CompletionRequest(model=route.model_id, prompt=prompt, system=self.system_prompt,
                                     max_tokens=max_tokens, timeout_s=route.timeout_s)

        caller = ResilientCaller(
            self.providers, self.retry, sleep=self.sleep, rate_limiters=self.rate_limiters,
            on_attempt=lambda a: self._audit(run_id, "attempt", subtask_id, purpose=purpose, **asdict(a)),
        )
        outcome = caller.call(chain, build_request, before_attempt)
        response = outcome.response
        cost = outcome.route.estimate_cost(response.input_tokens, response.output_tokens)
        breaker.charge(cost)
        res.cost_usd += cost
        self._audit(run_id, "model_call", subtask_id, purpose=purpose, route=outcome.route.name,
                    family=outcome.route.family, input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens, cost_usd=cost, latency_ms=response.latency_ms,
                    simulated=response.simulated, spent_usd=breaker.spent_usd)
        return outcome
