"""Wire planner, router, resilience, review, budget, approval and memory together."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from .approval import AUTO, ApprovalCallback, ApprovalGate, Policy, ProposedAction, deny_all
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .matrix import ModelMatrix, ModelSpec
from .memory import Memory
from .planner import (
    PLANNING_CAPABILITY,
    Document,
    Job,
    JobError,
    ModelPlanner,
    Planner,
    PlanningError,
    Subtask,
)
from .providers.base import CompletionRequest, Provider
from .providers.mock import MockProvider
from .resilience import AllModelsFailed, CallOutcome, RateLimiter, ResilientCaller, RetryPolicy
from .review import build_review_prompt, build_revision_prompt, parse_verdict, select_reviewers
from .router import OVER_BUDGET, NoRouteError, Router, estimate_tokens

DEFAULT_BUDGET_USD = 1.0
DEFAULT_MAX_ITERATIONS = 50
REVIEW_MAX_TOKENS = 200
PLAN_MAX_TOKENS = 800
PLAN_SUBTASK_ID = "_plan"
DOCUMENT_CONTEXT_CHARS = 6000
DEFAULT_SYSTEM_PROMPT = (
    "You are one step in a multi-step job. Answer the task directly and concisely."
)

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


@dataclass
class SubtaskResult:
    subtask_id: str
    capability: str
    difficulty: str | float
    status: str = "not_run"
    model: str | None = None
    reviewer: str | None = None
    review_status: str = "not_reviewed"
    review_notes: str = ""
    approval_status: str | None = None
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
    plan_source: str = "declared"  # declared or model
    planning: SubtaskResult | None = None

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
        matrix: ModelMatrix,
        providers: Mapping[str, Provider],
        *,
        memory: Memory | None = None,
        policy: Policy | None = None,
        approval: ApprovalCallback = deny_all,
        router: Router | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rate_limiters: Mapping[str, RateLimiter] | None = None,
        max_revisions: int = 1,
        review_enabled: bool = True,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        tools: Mapping[str, ToolFn] | None = None,
        planning_difficulty: str | float = "medium",
        max_plan_subtasks: int = 8,
    ) -> None:
        self.matrix = matrix
        self.providers = dict(providers)
        self.memory = memory or Memory()
        # Without a policy file only plain generation and tool steps run unattended.
        self.gate = ApprovalGate(policy or Policy(actions={"generate": AUTO, "tool": AUTO}), approval)
        self.router = router or Router(matrix, available_providers=self.providers.keys())
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = dict(rate_limiters or {})
        self.max_revisions = max_revisions
        self.review_enabled = review_enabled
        self.system_prompt = system_prompt
        self.tools = dict(tools or {})
        self.planning_difficulty = planning_difficulty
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
        plan = Planner(self.matrix.capabilities).plan(job) if declared else []
        self._check_tools(plan)
        budget = next(v for v in (budget_usd, job.budget_usd, DEFAULT_BUDGET_USD) if v is not None)
        cap = next(v for v in (max_iterations, job.max_iterations, DEFAULT_MAX_ITERATIONS) if v is not None)
        breaker = BudgetBreaker(budget, cap)
        run_id = run_id or uuid.uuid4().hex[:12]
        mode = "mock" if self.simulated else "live"
        results = {s.id: SubtaskResult(s.id, s.capability, s.difficulty) for s in plan}
        planning: SubtaskResult | None = None
        notes: list[str] = []

        self.memory.start_run(run_id, job.name, budget, mode)
        self._audit(run_id, "run_started", job=job.name, mode=mode, budget_usd=budget,
                    max_iterations=cap, plan_source="declared" if declared else "model",
                    plan=[s.id for s in plan] or None, documents=[d.name for d in job.documents] or None)
        stop_reason: str | None = None
        try:
            if not declared:
                planning = SubtaskResult(PLAN_SUBTASK_ID, PLANNING_CAPABILITY, self.planning_difficulty)
                plan = self._model_plan(run_id, job, breaker, planning)
                results = {s.id: SubtaskResult(s.id, s.capability, s.difficulty) for s in plan}
            for subtask in plan:
                self._run_subtask(run_id, job, subtask, results, breaker)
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
            run_id=run_id,
            job_name=job.name,
            status=status,
            stop_reason=stop_reason,
            subtasks=list(results.values()),
            budget_usd=budget,
            spent_usd=breaker.spent_usd,
            iterations=breaker.iterations,
            max_iterations=cap,
            simulated=self.simulated,
            notes=notes,
            plan_source="declared" if declared else "model",
            planning=planning,
        )
        self.memory.finish_run(run_id, status, breaker.spent_usd, breaker.iterations, stop_reason)
        self._audit(run_id, "run_finished", status=status, stop_reason=stop_reason,
                    spent_usd=breaker.spent_usd, iterations=breaker.iterations)
        return result

    # internals

    def _check_tools(self, plan: list[Subtask]) -> None:
        for subtask in plan:
            if subtask.tool is not None and subtask.tool not in self.tools:
                raise JobError(f"subtask '{subtask.id}' uses unknown tool '{subtask.tool}'")

    def _audit(self, run_id: str, event: str, subtask_id: str | None = None, **data: Any) -> None:
        self.memory.audit(run_id, event, subtask_id, **data)

    def _finish_subtask(self, run_id: str, res: SubtaskResult) -> None:
        self.memory.record_subtask(run_id, res.to_dict())
        self._audit(run_id, "subtask_finished", res.subtask_id, status=res.status, model=res.model,
                    reviewer=res.reviewer, review_status=res.review_status,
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

    def _model_plan(self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult) -> list[Subtask]:
        res.status = "running"

        def complete(prompt: str) -> str:
            est_in = estimate_tokens(prompt + self.system_prompt)
            try:
                chain = self.router.route(
                    PLANNING_CAPABILITY, self.planning_difficulty, remaining_budget=breaker.remaining_usd,
                    est_input_tokens=est_in, est_output_tokens=PLAN_MAX_TOKENS,
                )
            except NoRouteError as exc:
                if exc.reason == OVER_BUDGET:
                    raise BudgetExceeded(str(exc)) from exc
                raise PlanningError(f"no model can plan: {exc}") from exc
            self._audit(run_id, "routed", PLAN_SUBTASK_ID, purpose="plan",
                        chain=[m.name for m in chain], chosen=chain[0].name)
            try:
                outcome = self._call(run_id, PLAN_SUBTASK_ID, "plan", chain, prompt, PLAN_MAX_TOKENS, breaker, res)
            except AllModelsFailed as exc:
                raise PlanningError(f"planning call failed: {exc}") from exc
            res.model = outcome.spec.name
            return outcome.response.text

        def rejected(attempt: int, error: str, reply: str) -> None:
            self._audit(run_id, "plan_rejected", PLAN_SUBTASK_ID, attempt=attempt, error=error, reply=reply[:500])

        planner = ModelPlanner(complete, self.matrix.capabilities, max_subtasks=self.max_plan_subtasks,
                               on_rejected=rejected)
        plan = planner.plan(job)
        res.status = "done"
        res.output = json.dumps([s.id for s in plan])
        self._audit(run_id, "plan_accepted", PLAN_SUBTASK_ID, model=res.model, subtasks=[
            {"id": s.id, "capability": s.capability, "difficulty": s.difficulty,
             "depends_on": list(s.depends_on), "action": s.action} for s in plan
        ])
        return plan

    def _run_subtask(
        self, run_id: str, job: Job, subtask: Subtask, results: dict[str, SubtaskResult], breaker: BudgetBreaker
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
            description=f"{subtask.tool or subtask.capability} step '{subtask.id}'",
            inputs=inputs,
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
        task_prompt = str(gate.payload.get("prompt", subtask.prompt)) + self._context(
            subtask, results, job.documents
        )
        est_in = estimate_tokens(task_prompt + self.system_prompt)
        tried: list[str] = []
        prompt = task_prompt
        for revision in range(self.max_revisions + 1):
            try:
                chain = self.router.route(
                    subtask.capability, subtask.difficulty,
                    remaining_budget=breaker.remaining_usd,
                    est_input_tokens=est_in, est_output_tokens=subtask.max_tokens,
                    exclude_models=tried,
                )
            except NoRouteError as exc:
                if exc.reason == OVER_BUDGET:
                    raise BudgetExceeded(str(exc)) from exc
                if tried:  # nothing new to escalate to; keep the reviewed-but-failed output
                    res.status = "review_failed"
                    return
                res.status = "failed"
                res.error = str(exc)
                self._audit(run_id, "no_route", subtask.id, reason=str(exc))
                return
            self._audit(run_id, "routed", subtask.id, revision=revision,
                        chain=[m.name for m in chain], chosen=chain[0].name)
            try:
                outcome = self._call(run_id, subtask.id, "produce", chain, prompt,
                                     subtask.max_tokens, breaker, res)
            except AllModelsFailed as exc:
                res.status = "failed"
                res.error = str(exc)
                return
            res.model = outcome.spec.name
            res.output = outcome.response.text
            if not self.review_enabled:
                res.status = "unreviewed"
                res.review_status = "disabled"
                return
            review_status = self._review(run_id, subtask, outcome.spec, task_prompt, res, breaker)
            if review_status == "passed":
                res.status = "done"
                return
            if review_status != "failed":
                res.status = "unreviewed"
                return
            tried.append(outcome.spec.name)
            if revision == self.max_revisions:
                res.status = "review_failed"
                return
            prompt = build_revision_prompt(task_prompt, res.review_notes)
            self._audit(run_id, "revision", subtask.id, rejected_model=outcome.spec.name,
                        notes=res.review_notes)

    def _run_tool(
        self, run_id: str, job: Job, subtask: Subtask, payload: dict[str, Any],
        inputs: dict[str, str], res: SubtaskResult,
    ) -> None:
        name = subtask.tool or ""
        res.model = f"tool:{name}"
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

    def _review(
        self, run_id: str, subtask: Subtask, producer: ModelSpec, task_prompt: str,
        res: SubtaskResult, breaker: BudgetBreaker,
    ) -> str:
        review_prompt = build_review_prompt(task_prompt, res.output)
        est_in = estimate_tokens(review_prompt + self.system_prompt)
        try:
            reviewers = select_reviewers(
                self.router, producer, subtask.difficulty, remaining_budget=breaker.remaining_usd,
                est_input_tokens=est_in, est_output_tokens=REVIEW_MAX_TOKENS,
            )
        except NoRouteError as exc:
            if exc.reason == OVER_BUDGET:
                raise BudgetExceeded(str(exc)) from exc
            res.reviewer = None
            res.review_status = "no_other_family"
            res.review_notes = (
                f"no reviewer available from a family other than '{producer.family}'; "
                "output was not reviewed (self-review is not used)"
            )
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return res.review_status
        try:
            outcome = self._call(run_id, subtask.id, "review", reviewers, review_prompt,
                                 REVIEW_MAX_TOKENS, breaker, res)
        except AllModelsFailed as exc:
            res.reviewer = None
            res.review_status = "reviewer_failed"
            res.review_notes = f"all reviewer candidates failed: {exc}"
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return res.review_status
        verdict = parse_verdict(outcome.response.text)
        res.reviewer = outcome.spec.name
        res.review_status = "passed" if verdict.passed else "failed"
        res.review_notes = verdict.notes
        self._audit(run_id, "review", subtask.id, reviewer=outcome.spec.name,
                    reviewer_family=outcome.spec.family, producer_family=producer.family,
                    verdict=res.review_status, notes=verdict.notes)
        return res.review_status

    def _call(
        self, run_id: str, subtask_id: str, purpose: str, chain: list[ModelSpec], prompt: str,
        max_tokens: int, breaker: BudgetBreaker, res: SubtaskResult,
    ) -> CallOutcome:
        est_in = estimate_tokens(prompt + self.system_prompt)

        def before_attempt(spec: ModelSpec) -> None:
            breaker.check(spec.estimate_cost(est_in, max_tokens))
            breaker.tick()
            res.calls += 1

        def build_request(spec: ModelSpec) -> CompletionRequest:
            return CompletionRequest(model=spec.model_id, prompt=prompt,
                                     system=self.system_prompt, max_tokens=max_tokens)

        caller = ResilientCaller(
            self.providers, self.retry, sleep=self.sleep, rate_limiters=self.rate_limiters,
            on_attempt=lambda a: self._audit(run_id, "attempt", subtask_id, purpose=purpose, **asdict(a)),
        )
        outcome = caller.call(chain, build_request, before_attempt)
        response = outcome.response
        cost = outcome.spec.estimate_cost(response.input_tokens, response.output_tokens)
        breaker.charge(cost)
        res.cost_usd += cost
        self._audit(run_id, "model_call", subtask_id, purpose=purpose, model=outcome.spec.name,
                    family=outcome.spec.family, input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens, cost_usd=cost,
                    latency_ms=response.latency_ms, simulated=response.simulated,
                    spent_usd=breaker.spent_usd)
        return outcome
