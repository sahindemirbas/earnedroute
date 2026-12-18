"""Deterministic mock provider: no network, no keys, no real sleeping.

Every output is derived from a hash of the model name and the prompt, so the
same request always gives the same text, token counts and simulated latency.
Scenarios can make a model raise rate limits, timeouts or server errors a
fixed number of times, return a marked wrong answer that the mock reviewer
will reject (a fixed number of times, or whenever the prompt contains a given
phrase), return an invalid plan to an assignment request, or return a reply cut off
at max_tokens (flagged truncated). Outputs are
clearly labelled as simulated.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass

from ..planner import PLAN_MARKER
from ..review import REVIEW_OPENING_LINE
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
    invalid_plan_times: int = 0
    truncate_times: int = 0  # return a cut-off reply flagged truncated, as if max_tokens was hit
    truncate_below: int | None = None  # always truncate when the request's max_tokens is below this
    wrong_answer_when: str | None = None  # always answer wrong when the prompt contains this phrase
    retry_after: float | None = 1.0


def _digest(*parts: str) -> int:
    data = "\x1f".join(parts).encode("utf-8")
    return int.from_bytes(hashlib.sha256(data).digest()[:8], "big")


def _is_review_prompt(prompt: str) -> bool:
    return prompt.startswith(REVIEW_OPENING_LINE)


def _line_value(prompt: str, label: str) -> str:
    for line in prompt.splitlines():
        if line.startswith(label):
            return line[len(label) :].strip()
    return ""


def _roster_from_prompt(prompt: str) -> list[tuple[str, list[str], list[str]]]:
    """(route, default task types, demoted task types) in the order the prompt lists them."""
    routes: list[tuple[str, list[str], list[str]]] = []
    for line in prompt.splitlines():
        if line.startswith("Route: "):
            routes.append((line[len("Route: "):].strip(), [], []))
        elif routes and line.strip().startswith(("default for:", "demoted for:")):
            label, _, value = line.strip().partition(":")
            names = [v.strip() for v in value.split(",") if v.strip() and v.strip() != "none"]
            routes[-1][1 if label == "default for" else 2].extend(names)
    return routes


def mock_plan(prompt: str) -> str:
    """A fixed three step plan (gather, analyse, write) assigned from the roster in the request.

    Each step goes to the first listed route that is a default for its task
    type and not demoted for it, which is what a careful orchestrator would do.
    """
    try:
        limit = int(_line_value(prompt, "Maximum subtasks:") or 8)
    except ValueError:
        limit = 8
    goal = _line_value(prompt, "Goal:") or "the stated goal"
    roster = _roster_from_prompt(prompt)
    pins = dict(
        part.strip().split(" = ", 1) for part in _line_value(prompt, "Pinned by the user (use these):").split(",")
        if " = " in part
    )

    def assign(task_type: str) -> tuple[str, str]:
        if task_type in pins:
            return pins[task_type], f"pinned by the user for {task_type}"
        for name, defaults, demoted in roster:
            if task_type in defaults and task_type not in demoted:
                return name, f"roster default for {task_type} (simulated orchestrator)"
        for name, _defaults, demoted in roster:
            if task_type not in demoted:
                return name, f"no default for {task_type}; first route not demoted (simulated orchestrator)"
        return (roster[0][0] if roster else "none"), "no usable route"

    steps = [
        ("gather", "extraction", [], f"List the facts and figures needed for this goal: {goal}"),
        ("analyse", "reasoning", ["gather"], f"Analyse the gathered facts for this goal: {goal}"),
        ("write", "drafting", ["analyse"], f"Write the final answer for this goal: {goal}"),
    ][: max(1, limit)]
    kept = {s[0] for s in steps}
    plan = []
    for sid, task_type, deps, brief in steps:
        route, reason = assign(task_type)
        plan.append({"id": sid, "task_type": task_type, "route": route, "brief": brief, "reason": reason,
                     "depends_on": [d for d in deps if d in kept], "action": "generate"})
    return json.dumps({"subtasks": plan})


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
        if PLAN_MARKER in request.prompt:
            if scenario is not None and self._take(model, "invalid_plan", scenario.invalid_plan_times):
                text = "Here is the plan you asked for: {subtasks: [gather, analyse"
            else:
                text = mock_plan(request.prompt)
        elif _is_review_prompt(request.prompt):
            if WRONG_ANSWER_MARKER in request.prompt:
                text = "VERDICT: FAIL\nThe output contains a marked wrong answer (simulated review)."
            else:
                text = "VERDICT: PASS\nNo issues found (simulated review)."
        else:
            wrong = scenario is not None and (
                (scenario.wrong_answer_when is not None and scenario.wrong_answer_when in request.prompt)
                or self._take(model, "wrong", scenario.wrong_answer_times)
            )
            snippet = " ".join(request.prompt.split())[:60]
            text = f"[simulated output from {model}, ref {h % 100000:05d}] "
            if wrong:
                text += f"{WRONG_ANSWER_MARKER} "
            text += f"Response to: {snippet}"

        truncated = scenario is not None and (
            (scenario.truncate_below is not None and request.max_tokens < scenario.truncate_below)
            or self._take(model, "truncate", scenario.truncate_times)
        )
        if truncated:
            text = text[: max(1, len(text) // 2)]

        input_tokens = max(1, math.ceil(len((request.system or "") + request.prompt) / 4))
        output_tokens = max(1, min(request.max_tokens, 40 + h % 120))
        if truncated:
            output_tokens = request.max_tokens
        latency_ms = float(150 + (h >> 8) % 900)
        return CompletionResponse(
            text=text,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            simulated=True,
            truncated=truncated,
        )
