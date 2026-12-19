"""Planning, route assignment, risk and worker briefs for the orchestrator.

Orchestrator inherits these methods. They ask the orchestrator route for a
plan and have a second route verify it, fall back to one subtask when planning
fails, pick the producing route for each subtask, set its risk level and
write the agent worker's brief.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .agent import Brief
from .approval import NEEDS_APPROVAL
from .budget import BudgetBreaker
from .difficulty import estimate_subtask
from .planner import (
    AGENT_MODE,
    DOCUMENT_CONTEXT_CHARS,
    AssignmentPlanner,
    Document,
    Job,
    PlanningError,
    Subtask,
)
from .resilience import AllModelsFailed
from .roles import (
    PLAN_VERIFY_MAX_TOKENS,
    PLAN_VERIFY_SYSTEM_PROMPT,
    PlanVerdict,
    assess_risk,
    build_plan_revision_note,
    build_plan_verify_prompt,
    parse_plan_verdict,
)
from .roster import Route
from .run_types import (
    PLAN_SUBTASK_ID,
    USABLE_STATUSES,
    PlanNotReady,
    SubtaskResult,
)
from .selection import REVIEW_TASK_TYPE, NoRouteError
from .workcopy import workspace_listing

PLAN_MAX_TOKENS = 3000  # room for an eight subtask plan with briefs
FALLBACK_TASK_TYPE = "reasoning"
FALLBACK_SUBTASK_ID = "goal"

PRIOR_REPORT_CHARS = 1200  # of each earlier subtask's report in an agent brief
PRIOR_CONTEXT_CHARS = 6000  # of all earlier results together
PRIOR_FILES = 30


class AssignmentMixin:
    """Mixin for Orchestrator. Expects roster, selector, learner, gate, roles, lessons, _work, _audit,
    _emit, _call_untruncated and _role_route from the orchestrator.
    """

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

    def _orchestrator_plan(
        self, run_id: str, job: Job, breaker: BudgetBreaker, res: SubtaskResult, notes: list[str] | None = None
    ) -> list[Subtask]:
        res.status = "running"
        route = self.selector.orchestrator()
        if route is None:
            raise PlanningError(
                "no orchestrator route is available (set 'orchestrator' in the roster and "
                "configure its provider), or declare the subtasks in the job file"
            )
        res.route = route.name
        res.assigned_by = "roster_orchestrator"

        def complete(prompt: str) -> str:
            self._audit(run_id, "routed", PLAN_SUBTASK_ID, purpose="assign", route=route.name)
            try:
                outcome, limit = self._call_untruncated(
                    run_id, PLAN_SUBTASK_ID, "assign", [route], prompt, PLAN_MAX_TOKENS, breaker, res
                )
            except AllModelsFailed as exc:
                raise PlanningError(f"orchestrator call failed: {exc}") from exc
            if outcome.response.truncated:
                raise PlanningError(f"orchestrator plan was cut off at max_tokens={limit}")
            return outcome.response.text

        def rejected(attempt: int, error: str, reply: str) -> None:
            self._audit(run_id, "plan_rejected", PLAN_SUBTASK_ID, attempt=attempt, error=error, reply=reply[:500])

        listing = workspace_listing(self._work.path) if self._work is not None else None
        planner = AssignmentPlanner(
            complete,
            self.selector,
            max_subtasks=self.max_plan_subtasks,
            on_rejected=rejected,
            allowed_actions=self.gate.policy.actions,
            workspace_listing=listing,
            ask_risk=self.roles.risk.configured,
        )
        res.lessons, planner.notes = self.lessons.for_planner(run_id, PLAN_SUBTASK_ID)
        plan = planner.plan(job)
        if self.roles.plan_verifier.enabled:
            self._audit_plan(run_id, "plan_proposed", route, plan)
            plan = self._verify_plan(
                run_id, job, breaker, res, planner, plan, route, notes if notes is not None else []
            )
        res.status = "done"
        res.output = json.dumps([s.id for s in plan])
        self._audit(
            run_id,
            "plan_accepted",
            PLAN_SUBTASK_ID,
            orchestrator=route.name,
            subtasks=[
                {
                    "id": s.id,
                    "task_type": s.task_type,
                    "route": s.route,
                    "depends_on": list(s.depends_on),
                    "action": s.action,
                    "mode": s.mode,
                    "goal": s.prompt[:300] if s.mode else None,
                    "done_criteria": list(s.done_criteria) or None,
                }
                for s in plan
            ],
        )
        for s in plan:
            self._emit(
                "planned",
                subtask_id=s.id,
                task_type=s.task_type,
                route=s.route,
                mode=s.mode,
                goal=s.prompt,
                done_criteria=list(s.done_criteria),
                reason=s.reason,
            )
        return plan

    def _fallback_plan(
        self, run_id: str, job: Job, planning: SubtaskResult, exc: PlanningError, notes: list[str]
    ) -> list[Subtask]:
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
        self._audit(run_id, "plan_fallback", PLAN_SUBTASK_ID, reason=str(exc), task_type=task_type, route=route.name)
        done = (f"The goal is met: {' '.join(job.goal.split())}",) if self._work is not None else ()
        return [
            Subtask(
                id=FALLBACK_SUBTASK_ID,
                prompt=job.goal,
                task_type=task_type,
                done_criteria=done,
                reason="orchestrator plan unavailable; deterministic roster choice",
            )
        ]

    def _assign(
        self,
        run_id: str,
        subtask: Subtask,
        res: SubtaskResult,
        from_orchestrator: bool,
        documents: tuple[Document, ...] = (),
    ) -> Route:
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
                self._audit(run_id, "assignment_overridden", subtask.id, requested=subtask.route, problems=problems)
        if route is None:
            if subtask.task_type not in self.roster.task_types:
                self.selector.choose(subtask.task_type)  # raises NoRouteError with the usual message
            decision = self.learner.decide(
                self.selector,
                subtask.task_type,
                difficulty.bucket,
                can_probe=lambda r: self.review_enabled and bool(self.selector.reviewers(r)),
            )
            route, res.assigned_by, res.reason = decision.route, decision.source, decision.reason
            evidence = decision.evidence
            if decision.probe:
                res.probe = route.name
        self._audit(
            run_id,
            "assigned",
            subtask.id,
            task_type=subtask.task_type,
            route=route.name,
            assigned_by=res.assigned_by,
            reason=res.reason,
            difficulty=difficulty.bucket,
            difficulty_score=difficulty.score,
            difficulty_signals=list(difficulty.signals),
            probe=True if res.probe else None,
            evidence=evidence or None,
        )
        return route

    def _brief(
        self, subtask: Subtask, goal: str, results: Mapping[str, SubtaskResult], documents: tuple[Document, ...]
    ) -> Brief:
        """The worker's brief: the plan's goal and context plus bounded results of earlier subtasks."""
        parts = [subtask.context.strip()] if subtask.context.strip() else []
        if documents and not subtask.depends_on:
            parts.append(
                "Input documents:\n"
                + "\n\n".join(f"[{d.name}]\n{d.content[:DOCUMENT_CONTEXT_CHARS]}" for d in documents)
            )
        earlier = []
        for res in results.values():
            if res.subtask_id == subtask.id or res.status not in USABLE_STATUSES:
                continue
            files = ", ".join(res.files_changed[:PRIOR_FILES]) or "none"
            if len(res.files_changed) > PRIOR_FILES:
                files += f" and {len(res.files_changed) - PRIOR_FILES} more"
            earlier.append(
                f"[{res.subtask_id}] {res.mode} step, {res.status}\nFiles changed: {files}\n"
                f"Report: {res.output[:PRIOR_REPORT_CHARS]}"
            )
        if earlier:
            block = "\n\n".join(earlier)
            if len(block) > PRIOR_CONTEXT_CHARS:
                block = block[:PRIOR_CONTEXT_CHARS] + "\n[earlier results cut here]"
            parts.append("Results of earlier subtasks (their changes are in the workspace):\n" + block)
        return Brief(goal=goal, context="\n\n".join(parts), done_criteria=subtask.done_criteria)

    def _assess_risk(
        self, run_id: str, subtask: Subtask, res: SubtaskResult, from_orchestrator: bool, prompt: str
    ) -> None:
        """Set the subtask's risk level, review depth and security flag; record why."""
        policy = self.roles.risk
        found = assess_risk(
            declared=subtask.risk,
            from_orchestrator=from_orchestrator,
            security=subtask.security,
            action=subtask.action,
            needs_approval=self.gate.policy.mode_for(subtask.action) == NEEDS_APPROVAL,
            workspace=self._work is not None,
            texts=(prompt, subtask.context, *subtask.done_criteria),
            policy=policy,
        )
        res.risk, res.risk_source, res.risk_reason = found.level, found.source, found.reason
        res.review_depth = policy.depth(found.level)
        res.security = found.security
        self._audit(
            run_id,
            "risk_assessed",
            subtask.id,
            risk=found.level,
            source=found.source,
            reason=found.reason,
            review_depth=res.review_depth,
            security=found.security,
            security_reason=found.security_reason,
        )

    def _audit_plan(self, run_id: str, event: str, route: Route, plan: list[Subtask]) -> None:
        self._audit(run_id, event, PLAN_SUBTASK_ID, route=route.name, subtasks=self._plan_dicts(plan))

    @staticmethod
    def _plan_dicts(plan: list[Subtask]) -> list[dict[str, Any]]:
        out = []
        for st in plan:
            item: dict[str, Any] = {
                "id": st.id,
                "task_type": st.task_type,
                "route": st.route,
                "action": st.action,
                "depends_on": list(st.depends_on),
                "mode": st.mode,
                "goal": st.prompt,
            }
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

    def _verify_plan(
        self,
        run_id: str,
        job: Job,
        breaker: BudgetBreaker,
        res: SubtaskResult,
        planner: AssignmentPlanner,
        plan: list[Subtask],
        orchestrator: Route,
        notes: list[str],
    ) -> list[Subtask]:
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

    def _ask_plan_verifier(
        self,
        run_id: str,
        job: Job,
        breaker: BudgetBreaker,
        res: SubtaskResult,
        plan: list[Subtask],
        verifier: Route,
        orchestrator: Route,
        round_no: int,
    ) -> PlanVerdict | None:
        prompt = build_plan_verify_prompt(job.goal, self._plan_dicts(plan), self._work is not None)
        self._audit(run_id, "routed", PLAN_SUBTASK_ID, purpose="verify_plan", route=verifier.name)
        try:
            outcome, limit = self._call_untruncated(
                run_id,
                PLAN_SUBTASK_ID,
                "verify_plan",
                [verifier],
                prompt,
                PLAN_VERIFY_MAX_TOKENS,
                breaker,
                res,
                system=PLAN_VERIFY_SYSTEM_PROMPT,
            )
        except AllModelsFailed as exc:
            reason = f"plan verifier failed: {exc}"
            self._plan_checks.append(
                {"round": round_no, "verifier": verifier.name, "status": "failed", "notes": reason}
            )
            self._audit(run_id, "plan_verification_skipped", PLAN_SUBTASK_ID, reason=reason)
            return None
        if outcome.response.truncated:
            reason = f"the plan verifier's reply was cut off at max_tokens={limit}"
            self._plan_checks.append(
                {"round": round_no, "verifier": verifier.name, "status": "truncated", "notes": reason}
            )
            self._audit(run_id, "plan_verification_skipped", PLAN_SUBTASK_ID, reason=reason)
            return None
        verdict = parse_plan_verdict(outcome.response.text)
        status = "ready" if verdict.ready else "revise"
        self._plan_checks.append(
            {"round": round_no, "verifier": outcome.route.name, "status": status, "notes": verdict.notes[:1000]}
        )
        self._audit(
            run_id,
            "plan_verdict",
            PLAN_SUBTASK_ID,
            round=round_no,
            verifier=outcome.route.name,
            verifier_family=outcome.route.family,
            orchestrator_family=orchestrator.family,
            verdict=status,
            parsed=verdict.parsed,
            notes=verdict.notes[:1000],
        )
        self._emit("plan_verdict", verifier=outcome.route.name, verdict=status, round=round_no)
        return verdict
