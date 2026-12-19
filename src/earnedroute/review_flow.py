"""Review of a subtask's output: single-call and agent review, receipts and security.

Orchestrator inherits these methods. Deterministic checks run first, then a
reviewer from another family. An agent reviewer works in a throwaway copy, and
its pass must be backed by a passing check receipt when policy asks for one. A
security reviewer runs last for security-relevant subtasks.
"""

from __future__ import annotations

import dataclasses
from dataclasses import asdict

from .agent import (
    COMPLETED,
    STEP_LIMIT,
    TRUNCATED,
    AgentResult,
    Brief,
)
from .budget import BudgetBreaker
from .planner import (
    AGENT_MODE,
    Subtask,
)
from .receipts import PASSED, VALID, PendingCheck, path_digests, quoted_criterion_command
from .resilience import AllModelsFailed
from .review import (
    AGENT_REVIEW_GOAL,
    AgentVerdict,
    build_agent_review_context,
    build_receipt_recheck_context,
    build_review_prompt,
    parse_agent_verdict,
    parse_verdict,
)
from .roles import (
    DEPTH_CHECKS,
    DEPTH_THOROUGH,
    RISK_ORDER,
    SECURITY_REVIEW_MAX_FILE_CHARS,
    SECURITY_REVIEW_SYSTEM_PROMPT,
    build_security_review_prompt,
)
from .roster import Route
from .run_types import SubtaskResult
from .tools import build_toolset
from .workcopy import throwaway_copy, tracked_snapshot

REVIEW_CLOSING = "Check the work with the tools, then reply with only the JSON verdict."


class ReviewMixin:
    """Mixin for Orchestrator. Expects roster, selector, gate, roles, checks, review_runner, receipt_store,
    _work, _audit, _emit, _agent_events, _absorb, _raise_on_limits, _call_untruncated and _role_route.
    """

    def _verify(
        self,
        run_id: str,
        subtask: Subtask,
        producer: Route,
        task_prompt: str,
        res: SubtaskResult,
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
            return self._security_gate(
                run_id, subtask, producer, task_prompt, res.output, res, breaker, True if subtask.checks else None
            )
        reviewers = self._reviewer_chain(producer, res)
        if not reviewers:
            res.review_status = "no_other_family"
            res.review_notes = (
                f"no reviewer available from a family other than '{producer.family}'; "
                "output was not reviewed (self-review is not used)"
            )
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        review_prompt = build_review_prompt(task_prompt, res.output)
        try:
            outcome, limit = self._call_untruncated(
                run_id,
                subtask.id,
                "review",
                reviewers[:2],
                review_prompt,
                self.gate.policy.review_max_tokens,
                breaker,
                res,
            )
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
        self._audit(
            run_id,
            "review",
            subtask.id,
            reviewer=outcome.route.name,
            reviewer_family=outcome.route.family,
            producer_family=producer.family,
            verdict=res.review_status,
            notes=verdict.notes,
        )
        return self._security_gate(run_id, subtask, producer, task_prompt, res.output, res, breaker, verdict.passed)

    def _agent_review(
        self,
        run_id: str,
        subtask: Subtask,
        producer: Route,
        brief: Brief,
        res: SubtaskResult,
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
            return self._security_gate(
                run_id, subtask, producer, brief.render(), self._agent_material(res), res, breaker, None
            )
        reviewers = self._reviewer_chain(producer, res)
        if not reviewers:
            res.review_status = "no_other_family"
            res.review_notes = (
                f"no reviewer available from a family other than '{producer.family}'; "
                "the work was not reviewed (self-review is not used)"
            )
            self._audit(run_id, "review_skipped", subtask.id, reason=res.review_notes)
            return None
        criteria = brief.done_criteria or (f"The goal is met: {' '.join(brief.goal.split())}",)
        context = build_agent_review_context(
            Brief(brief.goal, brief.context, criteria).render(), res.output, res.files_changed
        )
        if subtask.reviewer_files:
            context += (
                "\n\nReviewer-only files, present in your copy and never shown to the worker: "
                f"{', '.join(sorted(subtask.reviewer_files))}. Where the worker had a file at the same "
                "path, yours replaces it in your copy."
            )
        review_brief = Brief(
            goal=AGENT_REVIEW_GOAL,
            context=context,
            done_criteria=criteria,
            closing=REVIEW_CLOSING,
        )
        result, verdict = self._run_review(run_id, subtask, reviewers, review_brief, criteria, res, breaker)
        if verdict is None:
            return None
        if (
            verdict.passed
            and self.gate.policy.review.require_receipt
            and not self._has_pass_receipt(run_id, res, criteria)
        ):
            # A pass with no passing check behind it is a claim. Ask once more for the checks themselves.
            commands = self._criterion_commands(criteria)
            self._audit(
                run_id,
                "review_without_receipt",
                subtask.id,
                reviewer=res.reviewer,
                attempt=1,
                action="asked again",
                commands=commands,
            )
            first_checks = list(res.checks)
            recheck = dataclasses.replace(
                review_brief, context=build_receipt_recheck_context(review_brief.context, commands)
            )
            result, verdict = self._run_review(run_id, subtask, reviewers, recheck, criteria, res, breaker)
            res.checks = first_checks + list(res.checks)
            if verdict is None:
                return None
            if verdict.passed and not self._has_pass_receipt(run_id, res, criteria):
                res.review_status = "no_receipt"
                res.review_notes = (
                    "the reviewer passed the work twice without a check that passed on these "
                    "files (review.require_receipt); not reviewed, and the worker's route is not "
                    "graded for the reviewer's omission"
                )
                self._audit(
                    run_id,
                    "review_without_receipt",
                    subtask.id,
                    reviewer=res.reviewer,
                    attempt=2,
                    action="unreviewed",
                    commands=commands,
                )
                self._emit(
                    "verdict",
                    subtask_id=subtask.id,
                    reviewer=res.reviewer,
                    status=res.review_status,
                    criteria=[],
                    findings=[res.review_notes],
                )
                return None
        reviewer = self.roster.get(res.reviewer)
        res.review_status = "passed" if verdict.passed else "failed"
        res.review_notes = verdict.notes()
        res.review_criteria = [asdict(c) for c in verdict.criteria]
        self._audit(
            run_id,
            "review",
            subtask.id,
            mode=AGENT_MODE,
            reviewer=reviewer.name,
            reviewer_family=reviewer.family,
            producer_family=producer.family,
            verdict=res.review_status,
            criteria=res.review_criteria,
            findings=list(verdict.findings),
            steps=result.steps,
        )
        self._emit(
            "verdict",
            subtask_id=subtask.id,
            reviewer=reviewer.name,
            status=res.review_status,
            criteria=res.review_criteria,
            findings=list(verdict.findings),
        )
        return self._security_gate(
            run_id, subtask, producer, brief.render(), self._agent_material(res), res, breaker, verdict.passed
        )

    def _run_review(
        self,
        run_id: str,
        subtask: Subtask,
        reviewers: list[Route],
        review_brief: Brief,
        criteria: tuple[str, ...],
        res: SubtaskResult,
        breaker: BudgetBreaker,
    ) -> tuple[AgentResult, AgentVerdict | None]:
        """One reviewer agent run in a throwaway copy. The verdict is None when the work stays unreviewed."""
        assert self._work is not None
        before = tracked_snapshot(self._work.path)
        pending: list[PendingCheck] = []
        # Reviewer-only files go into the throwaway copy; receipts count the worker's version of those paths.
        replace = path_digests(self._work.path, subtask.reviewer_files) if subtask.reviewer_files else None
        with throwaway_copy(self._work.path, overlay=subtask.reviewer_files) as copy:
            toolset = self._review_toolset(
                build_toolset(
                    copy, commands=self.gate.policy.commands, gate=self.gate, subtask_id=subtask.id, read_only=True
                ),
                copy,
                pending,
                replace,
            )
            result = self.review_runner.run(
                reviewers[:2],
                review_brief,
                toolset,
                breaker,
                run_id=run_id,
                subtask_id=subtask.id,
                limits=self.gate.policy.agent,
                on_event=self._agent_events(subtask.id, "reviewer"),
            )
        if tracked_snapshot(self._work.path) != before:
            # Only possible if a command wrote outside its own folder by absolute path.
            self._audit(run_id, "reviewer_touched_workspace", subtask.id)
        self._absorb(res, result, worker=False)
        self._raise_on_limits(result)
        res.reviewer = result.route or reviewers[0].name
        no_evidence = self._review_evidence(run_id, subtask.id, res.reviewer, pending, res)
        if result.status != COMPLETED:
            res.review_status = {TRUNCATED: "reviewer_truncated", STEP_LIMIT: "reviewer_step_limit"}.get(
                result.status, "reviewer_failed"
            )
            res.review_notes = f"the reviewer agent stopped early ({result.status}: {result.error}); not reviewed"
            self._audit(run_id, "review_skipped", subtask.id, reviewer=res.reviewer, reason=res.review_notes)
            self._emit(
                "verdict",
                subtask_id=subtask.id,
                reviewer=res.reviewer,
                status=res.review_status,
                criteria=[],
                findings=[res.review_notes],
            )
            return result, None
        verdict = parse_agent_verdict(result.report, criteria)
        if not verdict.parsed:
            res.review_status = "unparseable_verdict"
            res.review_notes = f"the reviewer's verdict could not be parsed ({verdict.error}); not reviewed"
            self._audit(
                run_id,
                "review_skipped",
                subtask.id,
                reviewer=res.reviewer,
                reason=res.review_notes,
                reply=result.report[:500],
            )
            self._emit(
                "verdict",
                subtask_id=subtask.id,
                reviewer=res.reviewer,
                status=res.review_status,
                criteria=[],
                findings=[res.review_notes],
            )
            return result, None
        if no_evidence is not None:
            # None of the reviewer's commands ran: no evidence either way, so no grade (blocked or not_executed).
            res.review_status = no_evidence
            res.review_notes = "the reviewer's checks could not run: " + "; ".join(
                c["reason"] for c in res.checks if c["reason"]
            )
            self._audit(
                run_id,
                "review_skipped",
                subtask.id,
                reviewer=res.reviewer,
                reason=res.review_notes,
                check_state=no_evidence,
            )
            self._emit(
                "verdict",
                subtask_id=subtask.id,
                reviewer=res.reviewer,
                status=res.review_status,
                criteria=[],
                findings=[res.review_notes],
            )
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
            self._audit(
                run_id,
                "risk_raised",
                subtask.id,
                risk=res.risk,
                previous=before,
                reason=res.risk_reason,
                review_depth=res.review_depth,
                security=res.security,
                files=hits[:20],
            )

    def _reviewer_chain(self, producer: Route, res: SubtaskResult) -> list[Route]:
        reviewers = self.selector.reviewers(producer)
        if res.review_depth == DEPTH_THOROUGH:
            reviewers = sorted(reviewers, key=lambda r: -r.tier)  # stable: same tier keeps preference order
        return reviewers

    def _checks_only(self, run_id: str, subtask: Subtask, res: SubtaskResult) -> None:
        res.review_status = "checks_only"
        res.review_notes = f"risk {res.risk}: review depth '{DEPTH_CHECKS}', deterministic checks only, no model review"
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

    def _security_gate(
        self,
        run_id: str,
        subtask: Subtask,
        producer: Route,
        task: str,
        material: str,
        res: SubtaskResult,
        breaker: BudgetBreaker,
        passed: bool | None,
    ) -> bool | None:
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
                run_id,
                subtask.id,
                "security_review",
                [route],
                build_security_review_prompt(task, material),
                self.gate.policy.review_max_tokens,
                breaker,
                res,
                system=SECURITY_REVIEW_SYSTEM_PROMPT,
            )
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
        self._audit(
            run_id,
            "security_review",
            subtask.id,
            reviewer=route.name,
            reviewer_family=route.family,
            producer_family=producer.family,
            verdict=res.security_status,
            notes=verdict.notes,
            risk=res.risk,
        )
        if verdict.passed:
            return passed
        res.review_status = "security_failed"
        res.review_notes = f"Security review: {verdict.notes}"
        return False
