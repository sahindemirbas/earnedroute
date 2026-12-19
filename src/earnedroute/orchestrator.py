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

Orchestrator keeps the run loop and the model calls. Its other methods come
from mixins: assignment.py (planning, routes, risk, briefs), escalation.py
(produce, revise, escalate), review_flow.py (review and security) and
runhooks.py (receipts, pre-checks, resume). Result types live in run_types.py.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .agent import AgentRunner
from .approval import AUTO, ApprovalCallback, ApprovalGate, Policy, deny_all
from .assignment import (  # noqa: F401
    FALLBACK_SUBTASK_ID,
    FALLBACK_TASK_TYPE,
    PLAN_MAX_TOKENS,
    PRIOR_CONTEXT_CHARS,
    PRIOR_FILES,
    PRIOR_REPORT_CHARS,
    AssignmentMixin,
)
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .escalation import EscalationMixin
from .learning import Learner
from .ledger import Ledger
from .lessons import EXTRACT_MAX_TOKENS, LessonKeeper
from .memory import Memory
from .parallel import current_override, run_parallel
from .planner import (
    DOCUMENT_CONTEXT_CHARS,
    Job,
    JobError,
    Planner,
    PlanningError,
    Subtask,
)
from .providers.base import CompletionRequest, Provider
from .providers.mock import MockProvider
from .resilience import AllModelsFailed, CallOutcome, RateLimiter, ResilientCaller, RetryPolicy
from .review import AGENT_REVIEW_SYSTEM_PROMPT
from .review_flow import REVIEW_CLOSING, ReviewMixin  # noqa: F401
from .roles import effort_for
from .roster import Roster, Route
from .run_types import (  # noqa: F401
    PLAN_SUBTASK_ID,
    TRUNCATED_NEXT,
    USABLE_STATUSES,
    CheckFn,
    PlanNotReady,
    RunResult,
    SubtaskResult,
    ToolCall,
    ToolFn,
)
from .runhooks import RunHooks
from .sandbox import SandboxError, check_sandbox
from .selection import RouteSelector, estimate_tokens
from .workcopy import WorkingCopy

# The noqa: F401 imports above keep names that used to be defined here importable from this module.

DEFAULT_BUDGET_USD = 1.0
DEFAULT_MAX_ITERATIONS = 50
DEFAULT_SYSTEM_PROMPT = "You are one step in a multi-step job. Answer the task directly and concisely."

DEFAULT_RUNS_DIR = "earnedroute-runs"  # working copies of workspace jobs go here
EventFn = Callable[[str, dict[str, Any]], None]

# The role whose effort level applies to each model call purpose.
PURPOSE_ROLES = {
    "assign": "planner",
    "produce": "worker",
    "review": "reviewer",
    "verify_plan": "plan_verifier",
    "security_review": "security_reviewer",
    "lesson": "planner",
}


class Orchestrator(AssignmentMixin, EscalationMixin, ReviewMixin, RunHooks):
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
        self.selector = RouteSelector(
            roster, ledger=self.ledger, pins=policy.pins, available_providers=self.providers.keys()
        )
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
        runner_args = dict(
            policy=policy, retry=self.retry, sleep=sleep, rate_limiters=self.rate_limiters, audit=self.memory.audit
        )
        self.agent_runner = AgentRunner(self.providers, **runner_args)
        self.review_runner = AgentRunner(
            self.providers, system_prompt=AGENT_REVIEW_SYSTEM_PROMPT, role="reviewer", **runner_args
        )
        self._work: WorkingCopy | None = None  # set for the duration of a workspace run
        self.roles = policy.roles
        self.agent_runner.effort_for = lambda route: self._effort("worker", route)
        self.review_runner.effort_for = lambda route: self._effort("reviewer", route)
        self._plan_checks: list[dict[str, Any]] = []
        self.lessons = LessonKeeper(
            self.memory, policy.lessons, self._known_secrets() if policy.lessons.enabled else ()
        )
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
                self._work = (
                    self._resume_ctx.work
                    if self._resume_ctx is not None and self._resume_ctx.work
                    else WorkingCopy.prepare(source, in_place=in_place, runs_dir=self.runs_dir, run_id=run_id)
                )
            except (ValueError, OSError) as exc:
                raise JobError(f"workspace: {exc}") from exc
            if in_place:
                notes.append(f"in-place run: agents changed files in {self._work.path} directly")
            else:
                notes.append(
                    f"working copy: {self._work.path}; the original folder {self._work.source} was not changed"
                )
        self.lessons.start(self._work.source.name if self._work is not None else job.name)
        self._breaker = breaker

        if not self._begin_run(run_id, job, budget, mode, cap, breaker, notes):
            self.memory.start_run(run_id, job.name, budget, mode)
            self._audit(
                run_id,
                "run_started",
                job=job.name,
                mode=mode,
                budget_usd=budget,
                max_iterations=cap,
                plan_source=plan_source,
                plan=[s.id for s in plan] or None,
                documents=[d.name for d in job.documents] or None,
                workspace=None if self._work is None else str(self._work.path),
                workspace_source=None if self._work is None else str(self._work.source),
            )
            self._record_run_state(run_id, job, cap)
        stop_reason: str | None = None
        for doc in job.documents:
            if len(doc.content) > DOCUMENT_CONTEXT_CHARS:
                notes.append(
                    f"document {doc.name} truncated to {DOCUMENT_CONTEXT_CHARS} of "
                    f"{len(doc.content)} characters for the workers"
                )
                self._audit(
                    run_id, "document_truncated", document=doc.name, chars=len(doc.content), kept=DOCUMENT_CONTEXT_CHARS
                )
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
            self._audit(
                run_id, "run_interrupted", reason="interrupted by the user (SIGINT)", spent_usd=breaker.spent_usd
            )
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
            notes.append(
                f"spent {breaker.spent_usd:.6f} USD, {breaker.overrun_usd:.6f} USD over the budget of "
                f"{budget:.6f} USD: a call cost more than its pre-call estimate; no further calls were made"
            )
            self._audit(
                run_id,
                "budget_overrun",
                overrun_usd=breaker.overrun_usd,
                spent_usd=breaker.spent_usd,
                budget_usd=budget,
            )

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
            plan_source=plan_source,
            planning=planning,
            demoted=demoted,
            workspace=None if work is None else str(work.path),
            workspace_source=None if work is None else str(work.source),
            in_place=bool(work and work.in_place),
            changes=changes,
            probes=[f"{r.subtask_id}/{r.probe}" for r in results.values() if r.probe],
            plan_verification=list(self._plan_checks),
        )
        self._after_run(result)
        self.memory.finish_run(run_id, status, breaker.spent_usd, breaker.iterations, stop_reason)
        self._audit(
            run_id,
            "run_finished",
            status=status,
            stop_reason=stop_reason,
            spent_usd=breaker.spent_usd,
            iterations=breaker.iterations,
        )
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
        self._audit(
            run_id,
            "subtask_finished",
            res.subtask_id,
            status=res.status,
            route=res.route,
            reviewer=res.reviewer,
            review_status=res.review_status,
            grades=res.grades or None,
            cost_usd=res.cost_usd,
            error=res.error,
        )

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
            outcome = self._call(
                run_id, res.subtask_id, "lesson", [route], prompt, EXTRACT_MAX_TOKENS, self._breaker, res
            )
        except (AllModelsFailed, BudgetExceeded, IterationLimitReached) as exc:
            self._audit(run_id, "lesson_phrasing_failed", res.subtask_id, route=route.name, reason=str(exc))
            return None
        return outcome.response.text

    def _effort(self, role: str, route: Route) -> str | None:
        return effort_for(role, route.effort, self.roles.effort)

    def _role_route(self, role: str) -> Route | None:
        name = self.roster.roles.get(role)
        if name is None:
            return None
        route = self.roster.get(name)
        return route if self.selector.usable(route) else None

    def _run_tool(
        self,
        run_id: str,
        job: Job,
        subtask: Subtask,
        payload: dict[str, Any],
        inputs: dict[str, str],
        res: SubtaskResult,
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
        self._audit(run_id, "tool_call", subtask.id, tool=name, output_chars=len(output), output_preview=output[:300])

    def _call_untruncated(
        self,
        run_id: str,
        subtask_id: str,
        purpose: str,
        chain: list[Route],
        prompt: str,
        max_tokens: int,
        breaker: BudgetBreaker,
        res: SubtaskResult,
        system: str | None = None,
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
        self._audit(
            run_id,
            "output_truncated",
            subtask_id,
            purpose=purpose,
            route=outcome.route.name,
            max_tokens=max_tokens,
            retry_max_tokens=retry_tokens if retrying else None,
        )
        if not retrying:
            return outcome, max_tokens
        retried = self._call(run_id, subtask_id, purpose, [outcome.route], prompt, retry_tokens, breaker, res, system)
        if retried.response.truncated:
            self._audit(
                run_id,
                "output_truncated",
                subtask_id,
                purpose=purpose,
                route=retried.route.name,
                max_tokens=retry_tokens,
                retry_max_tokens=None,
            )
        return retried, retry_tokens

    def _call(
        self,
        run_id: str,
        subtask_id: str,
        purpose: str,
        chain: list[Route],
        prompt: str,
        max_tokens: int,
        breaker: BudgetBreaker,
        res: SubtaskResult,
        system: str | None = None,
    ) -> CallOutcome:
        system = self.system_prompt if system is None else system
        role = PURPOSE_ROLES.get(purpose, "worker")
        est_in = estimate_tokens(prompt + system)

        def before_attempt(route: Route) -> None:
            breaker.check(route.estimate_cost(est_in, max_tokens))
            breaker.tick()
            res.calls += 1

        def build_request(route: Route) -> CompletionRequest:
            return CompletionRequest(
                model=route.model_id,
                prompt=prompt,
                system=system,
                max_tokens=max_tokens,
                timeout_s=route.timeout_s,
                effort=self._effort(role, route),
            )

        caller = ResilientCaller(
            self.providers,
            self.retry,
            sleep=self.sleep,
            rate_limiters=self.rate_limiters,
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
        self._audit(
            run_id,
            "model_call",
            subtask_id,
            purpose=purpose,
            route=outcome.route.name,
            family=outcome.route.family,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            cost_usd=cost,
            latency_ms=response.latency_ms,
            simulated=response.simulated,
            spent_usd=breaker.spent_usd,
        )
        return outcome
