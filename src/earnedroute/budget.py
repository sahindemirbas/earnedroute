"""Run-wide budget breaker and iteration cap.

One breaker is shared by every model call in a run: producer calls, reviews,
revisions and retries all count. Before each call the orchestrator checks the
estimated worst-case cost (prompt estimate plus max_tokens) against what is
left, so the limit is only exceeded if a provider reports more tokens than
estimated. After the call the real cost is charged.
"""

from __future__ import annotations


class BudgetExceeded(Exception):
    """The run cannot afford the next call."""


class IterationLimitReached(Exception):
    """The run reached its cap on model calls."""


class BudgetBreaker:
    def __init__(self, limit_usd: float, max_iterations: int | None = None) -> None:
        if limit_usd < 0:
            raise ValueError("budget limit must be non-negative")
        if max_iterations is not None and max_iterations < 1:
            raise ValueError("max_iterations must be at least 1")
        self.limit_usd = float(limit_usd)
        self.max_iterations = max_iterations
        self.spent_usd = 0.0
        self.iterations = 0
        self.tripped: str | None = None

    @property
    def overrun_usd(self) -> float:
        """How far actual spend went past the limit (0 when within it)."""
        return max(0.0, self.spent_usd - self.limit_usd)

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.limit_usd - self.spent_usd)

    def check(self, estimated_cost: float = 0.0) -> None:
        """Raise BudgetExceeded if the next call (at its estimated cost) does not fit."""
        if self.tripped:
            raise BudgetExceeded(self.tripped)
        if self.spent_usd + estimated_cost > self.limit_usd:
            self.tripped = (
                f"budget exhausted: next call needs about {estimated_cost:.6f} USD, "
                f"{self.remaining_usd:.6f} USD of {self.limit_usd:.6f} USD left"
            )
            raise BudgetExceeded(self.tripped)

    def tick(self) -> None:
        """Count one model call attempt, raising IterationLimitReached at the cap."""
        if self.max_iterations is not None and self.iterations >= self.max_iterations:
            raise IterationLimitReached(f"iteration cap of {self.max_iterations} model calls reached")
        self.iterations += 1

    def charge(self, cost_usd: float) -> None:
        """Record money already spent. Never raises; the next check() trips if needed."""
        if cost_usd < 0:
            raise ValueError("cost must be non-negative")
        self.spent_usd += cost_usd
        if self.spent_usd > self.limit_usd:
            self.tripped = (f"budget overrun: spent {self.spent_usd:.6f} USD of {self.limit_usd:.6f} USD, "
                            f"{self.overrun_usd:.6f} USD over the budget")
        elif self.spent_usd >= self.limit_usd and not self.tripped:
            self.tripped = f"budget exhausted: spent {self.spent_usd:.6f} of {self.limit_usd:.6f} USD"
