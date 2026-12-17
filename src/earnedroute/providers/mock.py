"""Deterministic mock provider: no network, no keys, no real sleeping.

Every output is derived from a hash of the model name and the prompt, so the
same request always gives the same text, token counts and simulated latency.
Scenarios can make a model raise rate limits, timeouts or server errors a
fixed number of times, or return a marked wrong answer that the mock reviewer
will reject. Outputs are clearly labelled as simulated.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from .base import (
    CompletionRequest,
    CompletionResponse,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
)

WRONG_ANSWER_MARKER = "MOCK-WRONG-ANSWER"


@dataclass(frozen=True)
class MockScenario:
    """Failure script for one mock model. Counts are consumed in this order."""

    rate_limit_times: int = 0
    timeout_times: int = 0
    error_times: int = 0
    wrong_answer_times: int = 0
    retry_after: float | None = 1.0


def _digest(*parts: str) -> int:
    data = "\x1f".join(parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(data).digest()[:8], "big")


def _is_review_prompt(prompt: str) -> bool:
    return "VERDICT: PASS" in prompt and "VERDICT: FAIL" in prompt


class MockProvider(Provider):
    name = "mock"

    def __init__(self, scenarios: Mapping[str, MockScenario] | None = None) -> None:
        self.scenarios = dict(scenarios or {})
        self._used: Counter[tuple[str, str]] = Counter()
        self.calls: list[CompletionRequest] = []

    def _take(self, model: str, kind: str, budget: int) -> bool:
        key = (model, kind)
        if self._used[key] < budget:
            self._used[key] += 1
            return True
        return False

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        model = request.model
        scenario = self.scenarios.get(model)
        if scenario is not None:
            if self._take(model, "rate_limit", scenario.rate_limit_times):
                raise RateLimitError(
                    f"mock: simulated rate limit for {model}", retry_after=scenario.retry_after
                )
            if self._take(model, "timeout", scenario.timeout_times):
                raise ProviderTimeout(f"mock: simulated timeout for {model}")
            if self._take(model, "error", scenario.error_times):
                raise ProviderError(
                    f"mock: simulated server error for {model}", status_code=503, retryable=True
                )

        h = _digest(model, request.system or "", request.prompt)
        if _is_review_prompt(request.prompt):
            if WRONG_ANSWER_MARKER in request.prompt:
                text = "VERDICT: FAIL\nThe output contains a marked wrong answer (simulated review)."
            else:
                text = "VERDICT: PASS\nNo issues found (simulated review)."
        else:
            wrong = scenario is not None and self._take(
                model, "wrong", scenario.wrong_answer_times
            )
            snippet = " ".join(request.prompt.split())[:60]
            text = f"[simulated output from {model}, ref {h % 100000:05d}] "
            if wrong:
                text += f"{WRONG_ANSWER_MARKER} "
            text += f"Response to: {snippet}"

        input_tokens = max(1, math.ceil(len((request.system or "") + request.prompt) / 4))
        output_tokens = max(1, min(request.max_tokens, 40 + h % 120))
        latency_ms = float(150 + (h >> 8) % 900)
        return CompletionResponse(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            simulated=True,
        )
