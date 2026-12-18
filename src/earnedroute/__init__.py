"""earnedroute: a role roster, an orchestrator model that writes a brief per subtask, workers that run as
tool-using agents (or single model calls), cross-family verifying review, and an outcome ledger
that changes future routing."""

__version__ = "0.2.0"

from .approval import (  # noqa: E402
    ApprovalDecision,
    ApprovalGate,
    Policy,
    ProposedAction,
    approve_all,
    deny_all,
    load_policy,
)
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached  # noqa: E402
from .ledger import Ledger  # noqa: E402
from .memory import AuditEntry, Memory  # noqa: E402
from .orchestrator import Orchestrator, RunResult, SubtaskResult  # noqa: E402
from .planner import Job, JobError, Planner, Subtask, load_job, parse_job  # noqa: E402
from .resilience import RateLimiter, ResilientCaller, RetryPolicy  # noqa: E402
from .roster import Roster, RosterError, Route, load_roster, parse_roster  # noqa: E402
from .selection import NoRouteError, RouteSelector  # noqa: E402

__all__ = [
    "ApprovalDecision",
    "ApprovalGate",
    "AuditEntry",
    "BudgetBreaker",
    "BudgetExceeded",
    "IterationLimitReached",
    "Job",
    "JobError",
    "Ledger",
    "Memory",
    "NoRouteError",
    "Orchestrator",
    "Planner",
    "Policy",
    "ProposedAction",
    "RateLimiter",
    "ResilientCaller",
    "RetryPolicy",
    "Roster",
    "RosterError",
    "Route",
    "RouteSelector",
    "RunResult",
    "Subtask",
    "SubtaskResult",
    "__version__",
    "approve_all",
    "deny_all",
    "load_job",
    "load_policy",
    "load_roster",
    "parse_job",
    "parse_roster",
]
