"""Provider interface and the error types shared by all providers."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CompletionRequest:
    """A single text completion request, independent of any vendor API."""

    model: str
    prompt: str
    system: str | None = None
    max_tokens: int = 512
    temperature: float | None = None
    timeout_s: float | None = None  # per-route request timeout; None uses the client default


@dataclass(frozen=True)
class CompletionResponse:
    """Normalised completion result. Token counts drive cost accounting."""

    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: float = 0.0
    simulated: bool = False
    # True when the model stopped because it hit max_tokens: the text is cut off.
    truncated: bool = False
    raw: dict[str, Any] | None = field(default=None, compare=False, repr=False)


class ProviderError(Exception):
    """Base error for provider failures. `retryable` tells the caller whether to retry."""

    retryable = False

    def __init__(
        self, message: str, *, status_code: int | None = None, retryable: bool | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        if retryable is not None:
            self.retryable = retryable


class RateLimitError(ProviderError):
    """HTTP 429 or an equivalent signal. `retry_after` is in seconds when known."""

    retryable = True

    def __init__(
        self, message: str, *, retry_after: float | None = None, status_code: int | None = 429
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after = retry_after


class ProviderTimeout(ProviderError):
    """The request did not complete in time."""

    retryable = True


class AuthError(ProviderError):
    """Missing or rejected credentials. Never retried, the caller fails over instead."""

    retryable = False


class Provider(abc.ABC):
    """A transport that turns a CompletionRequest into a CompletionResponse."""

    name: str = "base"

    @abc.abstractmethod
    def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Run one completion or raise a ProviderError subclass."""
