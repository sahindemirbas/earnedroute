"""Provider interface and the error types shared by all providers."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any

# Normalised stop reasons in CompletionResponse.stop_reason.
STOP_END = "end"  # the model finished its turn
STOP_TOOL_USE = "tool_use"  # the model wants tool calls run
STOP_MAX_TOKENS = "max_tokens"  # cut off at the output limit (also flagged `truncated`)
STOP_OTHER = "other"  # anything else (safety filter, unknown vendor value)


@dataclass(frozen=True)
class ToolSpec:
    """A tool the model may call: a name, a description and a JSON schema for its arguments."""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})


@dataclass(frozen=True)
class ToolCall:
    """One tool call requested by the model.

    `error` is set when the vendor sent arguments that could not be parsed; the
    agent loop feeds that back to the model instead of running the tool.
    `extra` keeps vendor data that must be echoed back on the next turn
    (for example a Gemini thought signature).
    """

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass(frozen=True)
class Message:
    """One entry of a conversation.

    role is user, assistant or tool. An assistant message may carry tool calls;
    a tool message carries the result of one call (tool_call_id, name, is_error).
    """

    role: str
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    is_error: bool = False


@dataclass(frozen=True)
class CompletionRequest:
    """A single completion request, independent of any vendor API.

    A plain call sets `prompt`. A conversation sets `messages` (then `prompt` is
    ignored) and may offer `tools`.
    """

    model: str
    prompt: str
    system: str | None = None
    max_tokens: int = 512
    temperature: float | None = None
    timeout_s: float | None = None  # per-route request timeout; None uses the client default
    messages: tuple[Message, ...] | None = None
    tools: tuple[ToolSpec, ...] = ()
    # Optional effort level (low, medium, high) mapped to each vendor's parameter; None sends nothing.
    effort: str | None = None

    def conversation(self) -> tuple[Message, ...]:
        """The messages to send: `messages` if given, else one user message holding `prompt`."""
        if self.messages is not None:
            return self.messages
        return (Message("user", self.prompt),)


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
    tool_calls: tuple[ToolCall, ...] = ()
    stop_reason: str = STOP_END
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
