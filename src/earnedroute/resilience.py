"""Retry with backoff, rate limit handling and failover across a model chain."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from .providers.base import (
    AuthError,
    CompletionRequest,
    CompletionResponse,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
)
from .roster import Route


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff without jitter, so delays are predictable and testable.

    A Retry-After hint from the provider is honoured when it is not longer than
    max_delay_s; a longer hint makes the caller fail over instead of waiting.
    """

    max_attempts: int = 3
    base_delay_s: float = 0.5
    multiplier: float = 2.0
    max_delay_s: float = 8.0

    def backoff(self, attempt: int) -> float:
        return min(self.max_delay_s, self.base_delay_s * self.multiplier ** (attempt - 1))

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float | None:
        """Delay before the next attempt, or None to stop retrying this model."""
        if attempt >= self.max_attempts:
            return None
        if retry_after is not None:
            return retry_after if retry_after <= self.max_delay_s else None
        return self.backoff(attempt)


class RateLimiter:
    """Client-side pacing: at most one request every `min_interval_s` seconds."""

    def __init__(
        self,
        min_interval_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.min_interval_s = min_interval_s
        self._clock = clock
        self._sleep = sleep
        self._next_free: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Thread-safe: each caller takes the next free slot under the lock, then waits outside it."""
        with self._lock:
            now = self._clock()
            wait = 0.0
            if self._next_free is not None and self._next_free > now:
                wait = self._next_free - now
            self._next_free = now + wait + self.min_interval_s
        if wait:
            self._sleep(wait)
        return wait


@dataclass(frozen=True)
class Attempt:
    model: str
    attempt: int
    outcome: str  # ok, rate_limited, timeout, error, auth_error, unavailable
    error: str | None = None
    delay_s: float = 0.0
    will_retry: bool = False


@dataclass
class CallOutcome:
    route: Route
    response: CompletionResponse
    attempts: list[Attempt] = field(default_factory=list)


class AllModelsFailed(Exception):
    def __init__(self, message: str, attempts: list[Attempt]) -> None:
        super().__init__(message)
        self.attempts = attempts


def classify(exc: ProviderError) -> str:
    if isinstance(exc, RateLimitError):
        return "rate_limited"
    if isinstance(exc, ProviderTimeout):
        return "timeout"
    if isinstance(exc, AuthError):
        return "auth_error"
    return "error"


class ResilientCaller:
    """Walk a model chain: retry retryable errors with backoff, then fail over."""

    def __init__(
        self,
        providers: Mapping[str, Provider],
        retry: RetryPolicy | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        rate_limiters: Mapping[str, RateLimiter] | None = None,
        on_attempt: Callable[[Attempt], None] | None = None,
    ) -> None:
        self.providers = providers
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = dict(rate_limiters or {})
        self.on_attempt = on_attempt

    def _record(self, attempts: list[Attempt], attempt: Attempt) -> None:
        attempts.append(attempt)
        if self.on_attempt is not None:
            self.on_attempt(attempt)

    def call(
        self,
        chain: Sequence[Route],
        build_request: Callable[[Route], CompletionRequest],
        before_attempt: Callable[[Route], None] | None = None,
    ) -> CallOutcome:
        """Return the first successful response. Exceptions raised by
        `before_attempt` (budget, iteration cap) propagate unchanged."""
        attempts: list[Attempt] = []
        for route in chain:
            provider = self.providers.get(route.provider_key)
            if provider is None:
                self._record(
                    attempts,
                    Attempt(route.name, 0, "unavailable", f"no provider '{route.provider}' configured"),
                )
                continue
            attempt = 0
            while True:
                attempt += 1
                if before_attempt is not None:
                    before_attempt(route)
                limiter = self.rate_limiters.get(route.provider_key) or self.rate_limiters.get(route.provider)
                if limiter is not None:
                    limiter.acquire()
                try:
                    response = provider.complete(build_request(route))
                except ProviderError as exc:
                    delay = None
                    if exc.retryable:
                        delay = self.retry.delay_for(attempt, getattr(exc, "retry_after", None))
                    self._record(
                        attempts,
                        Attempt(
                            route.name,
                            attempt,
                            classify(exc),
                            str(exc),
                            delay or 0.0,
                            will_retry=delay is not None,
                        ),
                    )
                    if delay is None:
                        break
                    self.sleep(delay)
                    continue
                self._record(attempts, Attempt(route.name, attempt, "ok"))
                return CallOutcome(route, response, attempts)
        names = ", ".join(route.name for route in chain) or "none"
        raise AllModelsFailed(f"all candidate models failed ({names})", attempts)
