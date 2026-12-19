"""Produce, revise and escalate one subtask.

Orchestrator inherits these methods. A subtask is produced on its route,
verified, revised on the same route, then escalated to a stronger route if it
still fails. Each outcome is graded in the ledger.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .agent import (
    BUDGET_EXHAUSTED,
    COMPLETED,
    ITERATION_LIMIT,
    STEP_LIMIT,
    TRUNCATED,
    AgentResult,
    Brief,
)
from .approval import ProposedAction
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .ledger import BAD, GOOD, OK
from .planner import (
    AGENT_MODE,
    Job,
    Subtask,
)
from .resilience import AllModelsFailed
from .review import (
    build_agent_revision_context,
    build_revision_prompt,
)
from .roster import Route
from .run_types import (
    TRUNCATED_NEXT,
    USABLE_STATUSES,
    SubtaskResult,
)
from .selection import NoRouteError
from .tools import build_toolset


class EscalationMixin:
    """Mixin for Orchestrator. Expects roster, selector, ledger, gate, agent_runner, _work, _audit, _emit,
    _call_untruncated and the assignment and review mixins from the orchestrator.
    """

    def _run_subtask(
        self,
        run_id: str,
        job: Job,
        subtask: Subtask,
        results: dict[str, SubtaskResult],
        breaker: BudgetBreaker,
        demoted: list[str],
        notes: list[str] | None = None,
    ) -> None:
        res = results[subtask.id]
        unmet = [d for d in subtask.depends_on if results[d].status not in USABLE_STATUSES]
        if unmet:
            res.status = "skipped"
            res.error = f"dependencies not satisfied: {', '.join(unmet)}"
            return

        inputs = {dep: results[dep].output for dep in subtask.depends_on}
        action = ProposedAction(
            subtask.action,
            subtask.id,
            {"prompt": subtask.prompt, **subtask.payload},
            description=f"{subtask.tool or subtask.task_type} step '{subtask.id}'",
            inputs=inputs,
        )
        gate = self.gate.review(action)
        res.approval_status = gate.status
        self._audit(
            run_id,
            "approval",
            subtask.id,
            action=subtask.action,
            status=gate.status,
            note=gate.note,
            payload=gate.payload if gate.status == "edited" else None,
        )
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
            route = self._assign(run_id, subtask, res, from_orchestrator=job.subtasks == (), documents=job.documents)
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
                return self._agent_attempt(run_id, subtask, target, brief, res, breaker, demoted=demoted, final=final)
        else:
            task_prompt = str(gate.payload.get("prompt", subtask.prompt)) + self._context(
                subtask, results, job.documents
            )
            res.goal = " ".join(str(gate.payload.get("prompt", subtask.prompt)).split())[:200]

            def attempt(target: Route, final: bool = False) -> str | None:
                return self._attempt(
                    run_id, subtask, target, task_prompt, res, breaker, demoted=demoted, final=final, notes=lesson_notes
                )

        self._emit(
            "subtask_started",
            subtask_id=subtask.id,
            task_type=subtask.task_type,
            route=route.name,
            mode=res.mode,
            goal=res.goal,
            reason=res.reason,
        )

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
            self._audit(
                run_id,
                "escalated",
                subtask.id,
                from_route=failed.name,
                to_route=target.name,
                reason=f"{failed.name} failed verification for {subtask.task_type}"
                if verdict == BAD
                else f"{failed.name} reply cut off at the output limit",
            )
            self._emit("escalated", subtask_id=subtask.id, from_route=failed.name, to_route=target.name)
            # The last allowed step records its own grade; an earlier one is graded here if it fails.
            final = (
                steps >= self.max_escalations
                or self.selector.escalation(target, subtask.task_type, exclude=tried) is None
            )
            verdict = attempt(target, final=final)
            if final:
                return

    def _attempt(
        self,
        run_id: str,
        subtask: Subtask,
        route: Route,
        task_prompt: str,
        res: SubtaskResult,
        breaker: BudgetBreaker,
        *,
        demoted: list[str] | None = None,
        final: bool = False,
        notes: str = "",
    ) -> str | None:
        """Produce and verify on one route with up to max_revisions fix rounds.

        Returns the grade (good, ok, bad) or None when the output could not be
        verified. The grade of a non-final attempt is recorded by the caller,
        because a bad grade there also means escalation.
        """
        chain = [route] + [
            r for r in self.selector.candidates(subtask.task_type, exclude=[route.name]) if r.tier == route.tier
        ][:1]  # one same-tier failover for transport errors
        res.route = route.name
        res.reviewer, res.review_status, res.review_notes = None, "not_reviewed", ""
        res.security_reviewer, res.security_status, res.security_notes = None, "not_run", ""
        worker_prompt = f"{task_prompt}\n\n{notes}" if notes else task_prompt  # approved lessons, worker only
        prompt = worker_prompt
        grade: str | None = BAD
        for revision in range(self.max_revisions + 1):
            self._audit(run_id, "routed", subtask.id, revision=revision, chain=[r.name for r in chain])
            try:
                outcome, limit = self._call_untruncated(
                    run_id, subtask.id, "produce", chain, prompt, subtask.max_tokens, breaker, res
                )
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
                res.error = (
                    f"output cut off at max_tokens={limit} on {producer.name}; raise max_tokens for "
                    f"this subtask (or max_output_tokens in policy.yaml) and run again"
                )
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

    def _grade(
        self, run_id: str, route: Route, subtask: Subtask, res: SubtaskResult, grade: str, demoted: list[str]
    ) -> None:
        res.grades[route.name] = grade
        newly = self.ledger.record(
            route.name, subtask.task_type, grade, run_id=run_id, subtask_id=subtask.id, difficulty=res.difficulty
        )
        self._audit(
            run_id,
            "ledger_outcome",
            subtask.id,
            route=route.name,
            task_type=subtask.task_type,
            grade=grade,
            difficulty=res.difficulty,
            probe=True if res.probe == route.name else None,
        )
        if newly:
            demoted.append(f"{route.name}/{subtask.task_type}")
            self._audit(
                run_id,
                "route_demoted",
                subtask.id,
                route=route.name,
                task_type=subtask.task_type,
                recent=self.ledger.recent(route.name, subtask.task_type),
            )

    def _agent_events(self, subtask_id: str, role: str) -> Callable[[str, dict[str, Any]], None]:
        pending: dict[str, Any] = {}

        def on_event(kind: str, data: dict[str, Any]) -> None:
            if kind == "tool_call":
                pending.update(data)
            elif kind == "tool_result":
                text = str(data.get("text", ""))
                lines = [ln for ln in text.splitlines() if ln.strip()]
                head = lines[1] if lines and lines[0].startswith("$ ") and len(lines) > 1 else (lines or [""])[0]
                self._emit(
                    "tool",
                    subtask_id=subtask_id,
                    role=role,
                    step=data.get("step"),
                    name=data.get("name"),
                    arguments=pending.get("arguments", {}),
                    ok=data.get("ok"),
                    result=head[:120],
                )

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
        self,
        run_id: str,
        subtask: Subtask,
        route: Route,
        brief: Brief,
        res: SubtaskResult,
        breaker: BudgetBreaker,
        *,
        demoted: list[str] | None = None,
        final: bool = False,
    ) -> str | None:
        """Agent version of _attempt: work, review in a throwaway copy, one revision in the same folder."""
        assert self._work is not None
        chain = [route] + [
            r for r in self.selector.candidates(subtask.task_type, exclude=[route.name]) if r.tier == route.tier
        ][:1]
        res.route = route.name
        res.reviewer, res.review_status, res.review_notes, res.review_criteria = None, "not_reviewed", "", []
        res.security_reviewer, res.security_status, res.security_notes = None, "not_run", ""
        current = brief
        grade: str | None = BAD
        for revision in range(self.max_revisions + 1):
            self._audit(run_id, "routed", subtask.id, revision=revision, chain=[r.name for r in chain], mode=AGENT_MODE)
            if revision:
                self._emit("revision", subtask_id=subtask.id, route=res.route, revision=revision)
            toolset = build_toolset(
                self._work.path, commands=self.gate.policy.commands, gate=self.gate, subtask_id=subtask.id
            )
            result = self.agent_runner.run(
                chain,
                current,
                toolset,
                breaker,
                run_id=run_id,
                subtask_id=subtask.id,
                limits=self.gate.policy.agent,
                on_event=self._agent_events(subtask.id, "worker"),
            )
            self._absorb(res, result, worker=True)
            self._raise_on_limits(result)
            res.route = result.route or res.route
            producer = self.roster.get(res.route)
            res.error = None
            if result.status == TRUNCATED:
                res.status = "truncated"
                res.error = (
                    f"agent reply cut off at the output limit on {producer.name}; raise agent.max_tokens "
                    "in policy.yaml and run again (not graded)"
                )
                grade = None
                if self.gate.policy.agent.escalate_on_truncation and self.escalation_enabled:
                    # Not graded: a cut-off reply says nothing about quality. The caller tries the next route.
                    self._audit(run_id, "truncation_escalation", subtask.id, route=producer.name)
                    grade = TRUNCATED_NEXT
                break
            if result.status == STEP_LIMIT:
                res.status = "step_limit"
                res.error = (
                    f"{result.error} on {producer.name}; raise agent.max_steps in policy.yaml or split the "
                    "task (not graded: a limit was reached, not a quality problem shown)"
                )
                grade = None
                break
            if result.status != COMPLETED:
                res.status = "failed"
                res.error = result.error
                grade = BAD
                break
            self._emit(
                "worker_report",
                subtask_id=subtask.id,
                route=producer.name,
                report=result.report,
                files=list(result.files_changed.all),
            )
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
            current = Brief(
                brief.goal,
                build_agent_revision_context(brief.context, res.review_notes),
                brief.done_criteria,
                notes=brief.notes,
            )
            self._audit(run_id, "revision", subtask.id, route=producer.name, notes=res.review_notes)
        if grade not in (None, TRUNCATED_NEXT) and (final or grade in (GOOD, OK)):
            self._grade(run_id, self.roster.get(res.route), subtask, res, grade, demoted or [])
        return grade
