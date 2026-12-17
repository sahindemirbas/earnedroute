"""Cross-family review: the reviewer must come from a different model family."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .matrix import ModelSpec
from .router import Router

REVIEW_CAPABILITY = "review"

REVIEW_TEMPLATE = (
    "You are reviewing another model's output for a task.\n"
    "Check it for factual errors, missing requirements and unsupported claims.\n"
    "Reply with a first line 'VERDICT: PASS' or 'VERDICT: FAIL', then short notes.\n\n"
    "Task:\n{task}\n\nOutput under review:\n{output}\n"
)

REVISION_TEMPLATE = (
    "{task}\n\nA reviewer rejected a previous answer with these notes:\n{notes}\n"
    "Write an improved answer."
)

_VERDICT_RE = re.compile(r"^\W*VERDICT\s*:\s*(PASS|FAIL)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Verdict:
    passed: bool
    notes: str
    parsed: bool = True


def build_review_prompt(task: str, output: str) -> str:
    return REVIEW_TEMPLATE.format(task=task, output=output)


def build_revision_prompt(task: str, notes: str) -> str:
    return REVISION_TEMPLATE.format(task=task, notes=notes or "(no notes given)")


def parse_verdict(text: str) -> Verdict:
    """Find the VERDICT line. A reply without one counts as a failed review."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _VERDICT_RE.match(line)
        if match:
            notes = "\n".join(lines[index + 1 :]).strip()
            return Verdict(match.group(1).upper() == "PASS", notes)
    return Verdict(False, "reviewer reply had no VERDICT line", parsed=False)


def select_reviewers(
    router: Router,
    producer: ModelSpec,
    difficulty: str | float,
    *,
    remaining_budget: float | None = None,
    est_input_tokens: int = 1000,
    est_output_tokens: int = 200,
) -> list[ModelSpec]:
    """Reviewer chain from families other than the producer's.

    Raises NoRouteError (from the router) when no other family can review, so
    the caller has to record that explicitly instead of falling back to
    self-review.
    """
    return router.route(
        REVIEW_CAPABILITY,
        difficulty,
        remaining_budget=remaining_budget,
        est_input_tokens=est_input_tokens,
        est_output_tokens=est_output_tokens,
        exclude_families={producer.family},
    )
