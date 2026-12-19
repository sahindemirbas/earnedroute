"""Difficulty estimate for a subtask: simple, medium or complex.

A small, explainable points score from signals that are known before any
model is called. It is a rule of thumb, not a trained classifier: each signal
adds or removes points, and the total picks the bucket. The bucket and the
list of signals that produced it go into the audit trail, so every estimate
can be checked by hand.

Points:
- brief length: over 600 characters +1, over 1500 characters +2
- attached documents: over 1500 characters +1, over 6000 characters +2
- done criteria: 2 or 3 +1, 4 or more +2
- dependencies: 2 or more +1
- agent mode (tools in a workspace) +1
- task type reasoning or coding +1
- words that suggest hard work (for example refactor, debug, prove) +1 each, at most +2
- words that suggest routine work (for example extract, list, classify) -1, only when no hard word matched

Buckets: total 0 or 1 is simple, 2 or 3 is medium, 4 or more is complex.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

SIMPLE, MEDIUM, COMPLEX = "simple", "medium", "complex"
BUCKETS = (SIMPLE, MEDIUM, COMPLEX)
MEDIUM_FROM = 2
COMPLEX_FROM = 4

HARD_WORDS = (
    "refactor",
    "debug",
    "prove",
    "proof",
    "optimise",
    "optimize",
    "architecture",
    "concurrency",
    "migrate",
    "migration",
    "security",
    "edge case",
    "trade-off",
    "tradeoff",
    "root cause",
    "multi-step",
    "algorithm",
)
ROUTINE_WORDS = (
    "extract",
    "list",
    "classify",
    "format",
    "translate",
    "rename",
    "copy",
    "summarise",
    "summarize",
    "label",
)
HARD_TASK_TYPES = ("reasoning", "coding")


@dataclass(frozen=True)
class Difficulty:
    bucket: str
    score: int
    signals: tuple[str, ...]  # one short line per signal that changed the score

    def to_dict(self) -> dict[str, object]:
        return {"bucket": self.bucket, "score": self.score, "signals": list(self.signals)}


def bucket_for(score: int) -> str:
    if score >= COMPLEX_FROM:
        return COMPLEX
    if score >= MEDIUM_FROM:
        return MEDIUM
    return SIMPLE


def _words(text: str, words: Iterable[str]) -> list[str]:
    lower = text.lower()
    return [w for w in words if re.search(r"\b" + re.escape(w), lower)]


def estimate(
    prompt: str,
    task_type: str,
    *,
    context: str = "",
    done_criteria: Iterable[str] = (),
    depends_on: Iterable[str] = (),
    document_chars: int = 0,
    agent: bool = False,
) -> Difficulty:
    """Score one subtask. Pure function: the same inputs always give the same result."""
    signals: list[str] = []
    score = 0

    def add(points: int, why: str) -> None:
        nonlocal score
        score += points
        signals.append(f"{why}: {points:+d}")

    brief = f"{prompt}\n{context}".strip()
    if len(brief) > 1500:
        add(2, f"brief {len(brief)} chars")
    elif len(brief) > 600:
        add(1, f"brief {len(brief)} chars")
    if document_chars > 6000:
        add(2, f"documents {document_chars} chars")
    elif document_chars > 1500:
        add(1, f"documents {document_chars} chars")
    criteria = len(tuple(done_criteria))
    if criteria >= 4:
        add(2, f"{criteria} done criteria")
    elif criteria >= 2:
        add(1, f"{criteria} done criteria")
    deps = len(tuple(depends_on))
    if deps >= 2:
        add(1, f"{deps} dependencies")
    if agent:
        add(1, "agent mode")
    if task_type in HARD_TASK_TYPES:
        add(1, f"task type {task_type}")
    hard = _words(brief, HARD_WORDS)
    if hard:
        add(min(2, len(hard)), "hard words " + ", ".join(hard[:2]))
    else:
        routine = _words(brief, ROUTINE_WORDS)
        if routine:
            add(-1, "routine words " + ", ".join(routine[:2]))
    score = max(0, score)
    return Difficulty(bucket_for(score), score, tuple(signals) or ("no signals",))


def estimate_subtask(subtask, *, document_chars: int = 0, agent: bool = False) -> Difficulty:
    """estimate() for a planner.Subtask."""
    return estimate(
        subtask.prompt,
        subtask.task_type,
        context=subtask.context,
        done_criteria=subtask.done_criteria,
        depends_on=subtask.depends_on,
        document_chars=document_chars,
        agent=agent,
    )
