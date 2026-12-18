"""Results, statuses and shared types of a run.

SubtaskResult and RunResult are what a run returns and what memory records.
The orchestrator mixins share the constants here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from .planner import (
    Document,
    PlanningError,
    Subtask,
)
from .runhooks import PRECHECK_PASSED

PLAN_SUBTASK_ID = "_plan"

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
