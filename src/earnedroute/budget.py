"""Run-wide budget breaker and iteration cap.

One breaker is shared by every model call in a run: producer calls, reviews,
revisions and retries all count. Before each call the orchestrator checks the
estimated worst-case cost (prompt estimate plus max_tokens) against what is
left, so the limit is only exceeded if a provider reports more tokens than
estimated. After the call the real cost is charged.

The breaker is thread-safe. When subtasks run on several workers (reserve_in_flight), each check
also counts the estimates of calls that other workers have in flight (a
reservation that the charge after the call replaces with the real cost), so
parallel calls cannot together pass the limit on their estimates.
"""

from __future__ import annotations

import threading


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
        self._lock = threading.RLock()
        self._reserved: dict[int, float] = {}  # thread id to the estimate of its call in flight
        self.reserve_in_flight = False  # set by parallel runs (parallel.py); off keeps the plain check

    def _reserved_by_others(self) -> float:
        me = threading.get_ident()
        return sum(v for k, v in self._reserved.items() if k != me)

    @property
    def overrun_usd(self) -> float:
        """How far actual spend went past the limit (0 when within it)."""
        return max(0.0, self.spent_usd - self.limit_usd)

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.limit_usd - self.spent_usd)

    def check(self, estimated_cost: float = 0.0) -> None:
        """Raise BudgetExceeded if the next call (at its estimated cost) does not fit.

        A call that fits holds its estimate as this thread's reservation until charge() or release().
        """
        with self._lock:
            if self.tripped:
                raise BudgetExceeded(self.tripped)
            others = self._reserved_by_others()
            if self.spent_usd + others + estimated_cost > self.limit_usd:
                in_flight = f", {others:.6f} USD reserved by calls in flight" if others else ""
                self.tripped = (
                    f"budget exhausted: next call needs about {estimated_cost:.6f} USD, "
                    f"{self.remaining_usd:.6f} USD of {self.limit_usd:.6f} USD left{in_flight}"
                )
                raise BudgetExceeded(self.tripped)
            if self.reserve_in_flight:
                self._reserved[threading.get_ident()] = estimated_cost

    def release(self) -> None:
        """Drop this thread's reservation (a call that failed without being charged)."""
        with self._lock:
            self._reserved.pop(threading.get_ident(), None)

    def tick(self) -> None:
        """Count one model call attempt, raising IterationLimitReached at the cap."""
        with self._lock:
            if self.max_iterations is not None and self.iterations >= self.max_iterations:
                raise IterationLimitReached(f"iteration cap of {self.max_iterations} model calls reached")
            self.iterations += 1

    def charge(self, cost_usd: float) -> None:
        """Record money already spent. Never raises; the next check() trips if needed."""
        if cost_usd < 0:
            raise ValueError("cost must be non-negative")
        with self._lock:
            self._reserved.pop(threading.get_ident(), None)
            self.spent_usd += cost_usd
            if self.spent_usd > self.limit_usd:
                self.tripped = (
                    f"budget overrun: spent {self.spent_usd:.6f} USD of {self.limit_usd:.6f} USD, "
                    f"{self.overrun_usd:.6f} USD over the budget"
                )
            elif self.spent_usd >= self.limit_usd and not self.tripped:
                self.tripped = f"budget exhausted: spent {self.spent_usd:.6f} of {self.limit_usd:.6f} USD"
