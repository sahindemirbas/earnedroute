"""earnedroute: performance-based multi-model orchestration with cross-family review."""

__version__ = "0.1.0"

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
from .matrix import MatrixError, ModelMatrix, ModelSpec, load_matrix, parse_matrix  # noqa: E402
from .memory import AuditEntry, Memory  # noqa: E402
from .orchestrator import Orchestrator, RunResult, SubtaskResult  # noqa: E402
from .planner import Job, JobError, Planner, Subtask, load_job, parse_job  # noqa: E402
from .resilience import RateLimiter, ResilientCaller, RetryPolicy  # noqa: E402
from .router import NoRouteError, Router  # noqa: E402

__all__ = [
    "ApprovalDecision",
    "ApprovalGate",
    "AuditEntry",
    "BudgetBreaker",
    "BudgetExceeded",
    "IterationLimitReached",
    "Job",
    "JobError",
    "MatrixError",
    "Memory",
    "ModelMatrix",
    "ModelSpec",
    "NoRouteError",
    "Orchestrator",
    "Planner",
    "Policy",
    "ProposedAction",
    "RateLimiter",
    "ResilientCaller",
    "RetryPolicy",
    "Router",
    "RunResult",
    "Subtask",
    "SubtaskResult",
    "__version__",
    "approve_all",
    "deny_all",
    "load_job",
    "load_matrix",
    "load_policy",
    "parse_job",
    "parse_matrix",
]
