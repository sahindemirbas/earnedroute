"""Agent worker loop: a model works in a workspace with tools until it reports.

A worker gets a brief (goal, context, done criteria), a workspace folder and a
tool set. The loop calls the model, runs the tool calls it asks for, feeds the
results back and repeats until the model answers without tool calls (its final
report) or a limit is hit. Every model call goes through ResilientCaller (retry
and failover) and the run's shared BudgetBreaker (budget check, iteration cap,
charge), the same accounting as single-call workers. Files changed are found by
comparing the workspace before and after, not by trusting the report.

Phase B wires this into the orchestrator: build a Brief from a subtask, call
`AgentRunner.run(...)` with the subtask's route chain and the run's breaker,
then hand `AgentResult` to the reviewer.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from .approval import AgentPolicy, Policy
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .providers.base import CompletionRequest, Message, Provider, ToolSpec
from .resilience import AllModelsFailed, CallOutcome, RateLimiter, ResilientCaller, RetryPolicy
from .roster import Route
from .selection import estimate_tokens
from .tools import FileChanges, ToolSet, diff_snapshots, snapshot

COMPLETED = "completed"
STEP_LIMIT = "step_limit"
BUDGET_EXHAUSTED = "budget_exhausted"
ITERATION_LIMIT = "iteration_limit"
TRUNCATED = "truncated"
ERROR = "error"
STATUSES = (COMPLETED, STEP_LIMIT, BUDGET_EXHAUSTED, ITERATION_LIMIT, TRUNCATED, ERROR)

AGENT_PURPOSE = "agent"
RESULT_PREVIEW_CHARS = 300  # tool result text kept in AgentResult and the audit trail
TRIMMED_RESULT_CHARS = 200  # what the context guard keeps of an old tool result

AGENT_SYSTEM_PROMPT = (
    "You are a worker agent. You get a brief and a workspace folder, and you have tools to list, read, "
    "search and change files and to run commands in that folder. Work in small steps: look before you "
    "change, check your change (for example by running the tests), and fix what fails. Tool errors are "
    "returned to you as text starting with 'error:'; read them and adjust. When the done criteria are met, "
    "or you cannot make progress, stop calling tools and reply with a short final report: what you "
    "changed, how you checked it, and anything left open. Do not claim checks you did not run."
)

AuditFn = Callable[..., None]  # audit(event, **data)
EventFn = Callable[[str, dict[str, Any]], None]  # on_event(kind, data) for live progress output


@dataclass(frozen=True)
class Brief:
    """What the orchestrator hands a worker."""

    goal: str
    context: str = ""
    done_criteria: tuple[str, ...] = ()
    closing: str = "Work in the workspace with the tools, then reply with your final report."
    notes: str = ""  # approved lessons from earlier runs, already rendered as quoted data (lessons.py)

    def render(self) -> str:
        parts = [f"Goal:\n{self.goal.strip()}"]
        if self.context.strip():
            parts.append(f"Context:\n{self.context.strip()}")
        if self.done_criteria:
            parts.append("Done when:\n" + "\n".join(f"- {c}" for c in self.done_criteria))
        if self.notes.strip():
            parts.append(self.notes.strip())
        parts.append(self.closing)
        return "\n\n".join(parts)


@dataclass(frozen=True)
class ToolCallRecord:
    step: int
    name: str
    arguments: dict[str, Any]
    ok: bool
    result: str  # first RESULT_PREVIEW_CHARS of the result text


@dataclass
class AgentResult:
    status: str = COMPLETED
    report: str = ""
    steps: int = 0  # model calls that produced a turn (truncation retries not counted)
    model_calls: int = 0  # every attempt, including retries and truncation retries
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    files_changed: FileChanges = field(default_factory=FileChanges)
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    route: str | None = None  # route that answered last
    error: str | None = None
    context_trims: int = 0
    simulated: bool = False

    @property
    def completed(self) -> bool:
        return self.status == COMPLETED

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["files_changed"] = self.files_changed.to_dict()
        return data


def message_chars(message: Message) -> int:
    return len(message.content) + sum(len(c.name) + len(json.dumps(c.arguments)) for c in message.tool_calls)


def guard_context(messages: list[Message], limit: int) -> int:
    """Shorten older tool results in place until the history fits `limit` characters.

    The brief (first message) and the results of the most recent turn are never
    shortened. Oldest results are shortened first. Returns how many were shortened.
    """
    total = sum(message_chars(m) for m in messages)
    if total <= limit:
        return 0
    last_assistant = max((i for i, m in enumerate(messages) if m.role == "assistant"), default=len(messages))
    trimmed = 0
    for i, m in enumerate(messages[:last_assistant]):
        if total <= limit:
            break
        if i == 0 or m.role != "tool" or len(m.content) <= TRIMMED_RESULT_CHARS:
            continue
        short = (
            m.content[:TRIMMED_RESULT_CHARS]
            + f"\n[older tool result shortened from {len(m.content)} characters to save context; "
            "call the tool again if you need it]"
        )
        if len(short) >= len(m.content):
            continue
        total -= len(m.content) - len(short)
        messages[i] = replace(m, content=short)
        trimmed += 1
    return trimmed


class AgentRunner:
    """Runs agent workers with shared providers, retry policy and audit trail.

    The orchestrator in phase B can build one from its own providers, retry,
    rate limiters and memory, and call run() per subtask.
    """

    def __init__(
        self,
        providers: Mapping[str, Provider],
        *,
        policy: Policy | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rate_limiters: Mapping[str, RateLimiter] | None = None,
        audit: AuditFn | None = None,
        system_prompt: str = AGENT_SYSTEM_PROMPT,
        role: str = "worker",
    ) -> None:
        self.providers = dict(providers)
        self.role = role  # worker or reviewer; written on every model_call audit entry
        self.policy = policy or Policy()
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = dict(rate_limiters or {})
        self.audit_fn = audit
        self.system_prompt = system_prompt
        self.effort_for: Callable[[Route], str | None] | None = None  # set by the orchestrator per role

    def _audit(self, run_id: str, event: str, subtask_id: str, **data: Any) -> None:
        if self.audit_fn is not None:
            self.audit_fn(run_id, event, subtask_id, **data)

    def run(
        self,
        chain: Sequence[Route],
        brief: Brief,
        toolset: ToolSet,
        breaker: BudgetBreaker,
        *,
        run_id: str = "agent",
        subtask_id: str = "agent",
        limits: AgentPolicy | None = None,
        on_event: EventFn | None = None,
    ) -> AgentResult:
        if not chain:
            raise ValueError("an agent needs at least one route")
        limits = limits or self.policy.agent
        emit = on_event or (lambda kind, data: None)
        root = toolset.workspace.root if toolset.workspace is not None else None
        before = snapshot(root) if root is not None else {}
        result = AgentResult()
        messages: list[Message] = [Message("user", brief.render())]
        tools = toolset.specs()
        routes = list(chain)
        self._audit(
            run_id,
            "agent_started",
            subtask_id,
            routes=[r.name for r in routes],
            goal=brief.goal[:300],
            tools=list(toolset.names),
            max_steps=limits.max_steps,
        )

        while True:
            if result.steps >= limits.max_steps:
                result.status = STEP_LIMIT
                result.error = f"step limit of {limits.max_steps} model calls reached before a final report"
                break
            trimmed = guard_context(messages, limits.context_chars)
            if trimmed:
                result.context_trims += trimmed
                self._audit(run_id, "agent_context_trimmed", subtask_id, shortened=trimmed)
            try:
                outcome = self._call_untruncated(
                    run_id, subtask_id, routes, messages, tools, limits.max_tokens, breaker, result
                )
            except BudgetExceeded as exc:
                result.status, result.error = BUDGET_EXHAUSTED, str(exc)
                break
            except IterationLimitReached as exc:
                result.status, result.error = ITERATION_LIMIT, str(exc)
                break
            except AllModelsFailed as exc:
                result.status, result.error = ERROR, str(exc)
                break
            result.steps += 1
            response = outcome.response
            # stay on the route that answered; keep the rest of the chain as fallback
            routes = [outcome.route] + [r for r in routes if r.name != outcome.route.name]
            if response.truncated:
                result.status = TRUNCATED
                result.report = response.text
                result.error = "model output was cut off at the output limit, also after one retry"
                break
            if not response.tool_calls:
                result.status = COMPLETED
                result.report = response.text
                emit("report", {"text": response.text})
                break
            if response.text.strip():
                emit("thought", {"text": response.text})
            messages.append(Message("assistant", response.text, tool_calls=response.tool_calls))
            for call in response.tool_calls:
                emit("tool_call", {"step": result.steps, "name": call.name, "arguments": call.arguments})
                tool_result = toolset.execute(call)
                preview = tool_result.text[:RESULT_PREVIEW_CHARS]
                result.tool_calls.append(
                    ToolCallRecord(result.steps, call.name, dict(call.arguments), tool_result.ok, preview)
                )
                self._audit(
                    run_id,
                    "agent_tool_call",
                    subtask_id,
                    step=result.steps,
                    tool=call.name,
                    arguments=_short_args(call.arguments),
                    ok=tool_result.ok,
                    result_preview=preview,
                )
                emit(
                    "tool_result",
                    {"step": result.steps, "name": call.name, "ok": tool_result.ok, "text": tool_result.text},
                )
                messages.append(
                    Message("tool", tool_result.text, tool_call_id=call.id, name=call.name, is_error=not tool_result.ok)
                )

        if root is not None:
            result.files_changed = diff_snapshots(before, snapshot(root))
        self._audit(
            run_id,
            "agent_finished",
            subtask_id,
            status=result.status,
            steps=result.steps,
            model_calls=result.model_calls,
            tool_calls=len(result.tool_calls),
            files_changed=result.files_changed.to_dict(),
            cost_usd=result.cost_usd,
            route=result.route,
            error=result.error,
            report_preview=result.report[:RESULT_PREVIEW_CHARS],
        )
        return result

    # -- model calls, with the same accounting as Orchestrator._call
    def _call_untruncated(
        self,
        run_id: str,
        subtask_id: str,
        chain: list[Route],
        messages: list[Message],
        tools: tuple[ToolSpec, ...],
        max_tokens: int,
        breaker: BudgetBreaker,
        result: AgentResult,
    ) -> CallOutcome:
        outcome = self._call(run_id, subtask_id, chain, messages, tools, max_tokens, breaker, result)
        if not outcome.response.truncated:
            return outcome
        retry_tokens = min(max_tokens * 2, self.policy.max_output_tokens)
        retrying = retry_tokens > max_tokens
        self._audit(
            run_id,
            "output_truncated",
            subtask_id,
            purpose=AGENT_PURPOSE,
            route=outcome.route.name,
            max_tokens=max_tokens,
            retry_max_tokens=retry_tokens if retrying else None,
        )
        if not retrying:
            return outcome
        retried = self._call(run_id, subtask_id, [outcome.route], messages, tools, retry_tokens, breaker, result)
        if retried.response.truncated:
            self._audit(
                run_id,
                "output_truncated",
                subtask_id,
                purpose=AGENT_PURPOSE,
                route=retried.route.name,
                max_tokens=retry_tokens,
                retry_max_tokens=None,
            )
        return retried

    def _call(
        self,
        run_id: str,
        subtask_id: str,
        chain: list[Route],
        messages: list[Message],
        tools: tuple[ToolSpec, ...],
        max_tokens: int,
        breaker: BudgetBreaker,
        result: AgentResult,
    ) -> CallOutcome:
        conversation = tuple(messages)
        tool_text = json.dumps([asdict(t) for t in tools])
        est_in = estimate_tokens(
            self.system_prompt
            + tool_text
            + "".join(m.content + json.dumps([asdict(c) for c in m.tool_calls]) for m in conversation)
        )

        def before_attempt(route: Route) -> None:
            breaker.check(route.estimate_cost(est_in, max_tokens))
            breaker.tick()
            result.model_calls += 1

        def build_request(route: Route) -> CompletionRequest:
            return CompletionRequest(
                model=route.model_id,
                prompt="",
                system=self.system_prompt,
                max_tokens=max_tokens,
                timeout_s=route.timeout_s,
                messages=conversation,
                tools=tools,
                effort=None if self.effort_for is None else self.effort_for(route),
            )

        caller = ResilientCaller(
            self.providers,
            self.retry,
            sleep=self.sleep,
            rate_limiters=self.rate_limiters,
            on_attempt=lambda a: self._audit(run_id, "attempt", subtask_id, purpose=AGENT_PURPOSE, **asdict(a)),
        )
        try:
            outcome = caller.call(chain, build_request, before_attempt)
        except BaseException:
            breaker.release()  # no charge follows: drop this call's budget reservation
            raise
        response = outcome.response
        cost = outcome.route.estimate_cost(response.input_tokens, response.output_tokens)
        breaker.charge(cost)
        result.cost_usd += cost
        result.input_tokens += response.input_tokens
        result.output_tokens += response.output_tokens
        result.route = outcome.route.name
        result.simulated = result.simulated or response.simulated
        self._audit(
            run_id,
            "model_call",
            subtask_id,
            purpose=AGENT_PURPOSE,
            role=self.role,
            route=outcome.route.name,
            family=outcome.route.family,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            cost_usd=cost,
            latency_ms=response.latency_ms,
            simulated=response.simulated,
            spent_usd=breaker.spent_usd,
            tool_calls=len(response.tool_calls),
            stop_reason=response.stop_reason,
        )
        return outcome


def _short_args(arguments: Mapping[str, Any], limit: int = 500) -> dict[str, Any]:
    """Tool arguments for the audit trail; long strings (file contents) are cut."""
    out: dict[str, Any] = {}
    for key, value in arguments.items():
        if isinstance(value, str) and len(value) > limit:
            out[key] = value[:limit] + f"... [{len(value)} characters]"
        else:
            out[key] = value
    return out


def run_agent(
    chain: Sequence[Route],
    brief: Brief,
    toolset: ToolSet,
    providers: Mapping[str, Provider],
    breaker: BudgetBreaker,
    *,
    policy: Policy | None = None,
    audit: AuditFn | None = None,
    run_id: str = "agent",
    subtask_id: str = "agent",
    on_event: EventFn | None = None,
    **runner_kwargs: Any,
) -> AgentResult:
    """One-shot helper around AgentRunner."""
    runner = AgentRunner(providers, policy=policy, audit=audit, **runner_kwargs)
    return runner.run(chain, brief, toolset, breaker, run_id=run_id, subtask_id=subtask_id, on_event=on_event)
