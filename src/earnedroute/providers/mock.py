"""Deterministic mock provider: no network, no keys, no real sleeping.

Every output is derived from a hash of the model name and the prompt, so the
same request always gives the same text, token counts and simulated latency.
Scenarios can make a model raise rate limits, timeouts or server errors a
fixed number of times, return a marked wrong answer that the mock reviewer
will reject (a fixed number of times, or whenever the prompt contains a given
phrase), return an invalid plan to an assignment request, or return a reply cut off
at max_tokens (flagged truncated). Outputs are
clearly labelled as simulated.

When a request offers tools, the mock acts as an agent. A scenario's
`agent_script` gives the turns: turn N is chosen by counting the assistant
messages already in the conversation, so the script is deterministic and a
retried call repeats the same turn. Without a script the mock lists the
workspace once and then reports.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..planner import PLAN_MARKER
from ..review import AGENT_REVIEW_GOAL, RECEIPT_RECHECK_MARKER, REVIEW_OPENING_LINE
from ..roles import PLAN_VERIFY_MARKER, SECURITY_REVIEW_OPENING_LINE
from .base import (
    STOP_END,
    STOP_MAX_TOKENS,
    STOP_TOOL_USE,
    CompletionRequest,
    CompletionResponse,
    Message,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
    ToolCall,
)

WRONG_ANSWER_MARKER = "MOCK-WRONG-ANSWER"
INSECURE_MARKER = "MOCK-INSECURE"  # the mock security reviewer fails material that contains this


@dataclass(frozen=True)
class MockTurn:
    """One scripted agent turn: tool calls to request, or (with no calls) the final report text."""

    calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    text: str = ""
    auto_verdict: bool = False  # reviewer turn: build the JSON verdict from the last command's real result

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MockTurn:
        """Build from {"calls": [{"tool": name, "args": {...}}], "text": "..."} (YAML friendly)."""
        calls = tuple((str(c["tool"]), dict(c.get("args") or {})) for c in data.get("calls") or [])
        return cls(calls=calls, text=str(data.get("text", "")))


def tool_turn(*calls: tuple[str, dict[str, Any]], text: str = "") -> MockTurn:
    return MockTurn(calls=tuple(calls), text=text)


def final_turn(text: str) -> MockTurn:
    return MockTurn(text=text)


def verdict_turn() -> MockTurn:
    """Final reviewer turn whose verdict follows the real exit code of the last command it ran."""
    return MockTurn(auto_verdict=True)


REVISION_MARKER = "A reviewer checked your previous attempt"
_EXIT_RE = re.compile(r"^exit code (-?\d+)", re.MULTILINE)


def _done_criteria(brief: str) -> list[str]:
    criteria, inside = [], False
    for line in brief.splitlines():
        if line.strip() == "Done when:":
            inside = True
        elif inside and line.startswith("- "):
            criteria.append(line[2:].strip())
        elif inside:
            break
    return criteria


_UNCHANGED_RE = re.compile(r"no file under (\S+?)/? (?:was|is|were) changed", re.IGNORECASE)
_CHANGED_HEADER = "Files the worker changed"


def _changed_files(brief: str) -> list[str]:
    """The detected file changes listed in the review brief (one '- path' line each)."""
    files, inside = [], False
    for line in brief.splitlines():
        if line.startswith(_CHANGED_HEADER):
            inside = True
        elif inside and line.startswith("- "):
            files.append(line[2:].strip())
        elif inside:
            break
    return [f for f in files if not f.startswith("... and ")]


def _unchanged_check(criterion: str, changed: list[str]) -> tuple[bool, str] | None:
    """Check a 'no file under DIR/ was changed' criterion against the detected file changes."""
    match = _UNCHANGED_RE.search(criterion)
    if not match:
        return None
    prefix = match.group(1).strip("/") + "/"
    hits = [f for f in changed if f.startswith(prefix)]
    listed = ", ".join(changed) or "none"
    if hits:
        return False, f"detected file changes: {listed}; changed under {prefix}: {', '.join(hits)}"
    return True, f"detected file changes: {listed}; none under {prefix}"


def auto_verdict(conversation: list[Message]) -> str:
    """The verdict a careful reviewer would give from the last command result in the conversation.

    A criterion of the form 'no file under DIR/ was changed' is checked against
    the detected file changes the review brief lists, not against the command.
    """
    brief = conversation[0].content if conversation else ""
    criteria = _done_criteria(brief) or ["the goal is met"]
    changed = _changed_files(brief)
    command, output = "", ""
    for message in conversation:
        if message.role == "assistant":
            for call in message.tool_calls:
                if call.name == "run_command":
                    command = str(call.arguments.get("command", ""))
        elif message.role == "tool" and message.name == "run_command":
            output = message.content
    if not command:
        evidence, passed, findings = "listed the workspace; the simulated reviewer ran no command", True, []
    else:
        match = _EXIT_RE.search(output)
        code = int(match.group(1)) if match else None
        lines = [ln.strip() for ln in output.splitlines()[2:] if ln.strip()]
        summary = re.sub(r" in [\d.]+s\b", "", lines[-1].strip("= ")) if lines else "no output"
        failures = [ln for ln in lines if ln.startswith(("FAIL", "ERROR", "AssertionError"))][:2]
        passed = code == 0
        evidence = f"ran {command}: exit code {code}, {summary}"
        findings = [] if passed else [f"{command} still fails: " + "; ".join(failures or [summary])]
    rows = []
    for c in criteria:
        check = _unchanged_check(c, changed)
        if check is None:
            rows.append({"criterion": c, "met": passed, "evidence": evidence})
            continue
        met, file_evidence = check
        rows.append({"criterion": c, "met": met, "evidence": file_evidence})
        if not met:
            findings.append(f"the brief said {c}, but {file_evidence.split('; ')[-1]}")
    overall = all(row["met"] for row in rows)
    verdict = {"verdict": "pass" if overall else "fail", "criteria": rows, "findings": findings}
    return json.dumps(verdict)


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
    agent_script: tuple[MockTurn, ...] | None = None  # turns played when the request offers tools
    revision_script: tuple[MockTurn, ...] | None = None  # worker turns after a reviewer rejected the work
    review_script: tuple[MockTurn, ...] | None = None  # turns played as a reviewer agent
    # reviewer turns when asked again for a check receipt (review.require_receipt); default: review_script
    recheck_script: tuple[MockTurn, ...] | None = None
    plan_reply: str | None = None  # fixed reply to an orchestrator planning request
    plan_verdicts: tuple[str, ...] = ()  # replies to plan verification requests, in order, then READY
    security_fail_times: int = 0  # fail this many security reviews, then judge by INSECURE_MARKER
    insecure_when: str | None = None  # as a worker, add INSECURE_MARKER when the prompt contains this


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
            routes.append((line[len("Route: ") :].strip(), [], []))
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
        part.strip().split(" = ", 1)
        for part in _line_value(prompt, "Pinned by the user (use these):").split(",")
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

    if "\nWorkspace listing:" in prompt:
        types = [t.strip() for t in _line_value(prompt, "Task types:").split(",") if t.strip()]
        task_type = "coding" if "coding" in types or not types else types[0]
        route, reason = assign(task_type)
        return json.dumps(
            {
                "subtasks": [
                    {
                        "id": "work",
                        "task_type": task_type,
                        "route": route,
                        "mode": "agent",
                        "reason": reason,
                        "depends_on": [],
                        "brief": {
                            "goal": goal,
                            "context": "Simulated orchestrator: the workspace listing is in the request.",
                            "done_criteria": [f"The goal is met in the workspace files: {goal}"],
                        },
                    }
                ]
            }
        )
    steps = [
        ("gather", "extraction", [], f"List the facts and figures needed for this goal: {goal}"),
        ("analyse", "reasoning", ["gather"], f"Analyse the gathered facts for this goal: {goal}"),
        ("write", "drafting", ["analyse"], f"Write the final answer for this goal: {goal}"),
    ][: max(1, limit)]
    kept = {s[0] for s in steps}
    plan = []
    for sid, task_type, deps, brief in steps:
        route, reason = assign(task_type)
        plan.append(
            {
                "id": sid,
                "task_type": task_type,
                "route": route,
                "brief": brief,
                "reason": reason,
                "depends_on": [d for d in deps if d in kept],
                "action": "generate",
            }
        )
    return json.dumps({"subtasks": plan})


class MockProvider(Provider):
    name = "mock"

    def __init__(
        self,
        scenarios: Mapping[str, MockScenario] | None = None,
        *,
        latency_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.scenarios = dict(scenarios or {})
        # Optional wall-clock wait per call, to measure parallel runs; off by default (the reported latency_ms
        # stays the simulated figure either way).
        self.latency_s = latency_s
        self._sleep = sleep
        self._used: Counter[tuple[str, str]] = Counter()
        self.calls: list[CompletionRequest] = []
        self._lock = threading.Lock()  # parallel subtasks share one provider

    def _take(self, model: str, kind: str, budget: int) -> bool:
        key = (model, kind)
        with self._lock:
            if self._used[key] < budget:
                self._used[key] += 1
                return True
            return False

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.calls.append(request)
        if self.latency_s > 0:
            self._sleep(self.latency_s)
        model = request.model
        scenario = self.scenarios.get(model)
        if scenario is not None:
            if self._take(model, "rate_limit", scenario.rate_limit_times):
                raise RateLimitError(f"mock: simulated rate limit for {model}", retry_after=scenario.retry_after)
            if self._take(model, "timeout", scenario.timeout_times):
                raise ProviderTimeout(f"mock: simulated timeout for {model}")
            if self._take(model, "error", scenario.error_times):
                raise ProviderError(f"mock: simulated server error for {model}", status_code=503, retryable=True)

        conversation = request.conversation()
        flat = "\n".join(m.content for m in conversation)
        calls: tuple[ToolCall, ...] = ()
        h = _digest(model, request.system or "", request.prompt if request.messages is None else flat)
        if request.tools:
            turn = sum(1 for m in conversation if m.role == "assistant")
            text, calls = self._agent_turn(model, scenario, turn, conversation)
        elif request.prompt.startswith(f"Plan verification request ({PLAN_VERIFY_MARKER})"):
            scripted = scenario.plan_verdicts if scenario is not None else ()
            index = self._used[(model, "plan_verdict")]
            self._used[(model, "plan_verdict")] += 1
            text = (
                scripted[index]
                if index < len(scripted)
                else "PLAN: READY\nThe plan covers the goal (simulated plan verifier)."
            )
        elif request.prompt.startswith(SECURITY_REVIEW_OPENING_LINE):
            if scenario is not None and self._take(model, "security_fail", scenario.security_fail_times):
                text = "VERDICT: FAIL\nA secret is written in plain text (simulated security review)."
            elif INSECURE_MARKER in request.prompt:
                text = "VERDICT: FAIL\nThe material contains a marked security problem (simulated security review)."
            else:
                text = "VERDICT: PASS\nNo security issues found (simulated security review)."
        elif PLAN_MARKER in request.prompt:
            if scenario is not None and self._take(model, "invalid_plan", scenario.invalid_plan_times):
                text = "Here is the plan you asked for: {subtasks: [gather, analyse"
            elif scenario is not None and scenario.plan_reply is not None:
                text = scenario.plan_reply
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
            if scenario is not None and scenario.insecure_when is not None and scenario.insecure_when in request.prompt:
                text += f"{INSECURE_MARKER} "
            text += f"Response to: {snippet}"

        truncated = scenario is not None and (
            (scenario.truncate_below is not None and request.max_tokens < scenario.truncate_below)
            or self._take(model, "truncate", scenario.truncate_times)
        )
        if truncated:
            text = text[: max(1, len(text) // 2)]
            calls = ()  # a reply cut off mid tool call carries no usable call

        prompt_chars = len(flat) + sum(len(json.dumps(c.arguments)) for m in conversation for c in m.tool_calls)
        if request.tools:
            prompt_chars += sum(len(t.description) + len(json.dumps(t.parameters)) for t in request.tools)
        input_tokens = max(1, math.ceil((len(request.system or "") + prompt_chars) / 4))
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
            tool_calls=calls,
            stop_reason=STOP_MAX_TOKENS if truncated else (STOP_TOOL_USE if calls else STOP_END),
        )

    @staticmethod
    def _agent_turn(
        model: str, scenario: MockScenario | None, turn: int, conversation: list[Message]
    ) -> tuple[str, tuple[ToolCall, ...]]:
        first = conversation[0].content if conversation else ""
        script = scenario.agent_script if scenario is not None else None
        if AGENT_REVIEW_GOAL in first:
            script = scenario.review_script if scenario is not None else None
            if RECEIPT_RECHECK_MARKER in first and scenario is not None and scenario.recheck_script is not None:
                script = scenario.recheck_script
            if script is None:
                script = (tool_turn(("list_dir", {"path": "."})), verdict_turn())
        elif REVISION_MARKER in first and scenario is not None and scenario.revision_script is not None:
            script = scenario.revision_script
        if script is None:
            script = (
                tool_turn(("list_dir", {"path": "."})),
                final_turn("Listed the workspace. No changes made (default mock agent, no script given)."),
            )
        if turn >= len(script):
            return f"[simulated agent report from {model}] Script finished; stopping.", ()
        step = script[turn]
        if step.auto_verdict:
            return auto_verdict(conversation), ()
        calls = tuple(
            ToolCall(id=f"mock-{turn}-{i}", name=name, arguments=dict(args))
            for i, (name, args) in enumerate(step.calls)
        )
        text = step.text if calls else f"[simulated agent report from {model}] {step.text}"
        return text, calls
