"""A local OpenAI-compatible HTTP proxy in front of the role roster.

`earnedroute serve` lets an existing tool use the routing by changing one base
URL. It is a thin routing proxy in front of your own provider accounts: it
picks a route with the same RouteSelector the job runs use (pins, ledger
demotions, roster defaults), calls it with the same retry, failover and rate
limiting (ResilientCaller), charges the cost to one server-wide budget breaker
and records every request in the audit trail. Prompt and reply text are never
stored.

Endpoints: POST /v1/chat/completions (OpenAI Chat Completions shape), POST
/v1/messages (Anthropic Messages shape), GET /v1/models and GET /healthz.
`stream: true` is answered as server-sent events built from the finished
response, not token by token.

Optional cascade (`serve.verify: heuristic` in policy.yaml): the reply is
checked by cheap deterministic rules and on failure the request is sent once to
the route's escalation target. Only then are good/bad outcomes written to the
ledger; these heuristic grades are weaker evidence than reviewed job grades.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

from .approval import Policy, PolicyError
from .budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from .dashboard import DashboardData, handle_dashboard, is_dashboard_path
from .ledger import BAD, GOOD, Ledger
from .memory import Memory
from .providers import LIVE_PROVIDER_ENV
from .providers.base import (
    STOP_MAX_TOKENS,
    STOP_TOOL_USE,
    CompletionRequest,
    CompletionResponse,
    Message,
    Provider,
    ToolCall,
    ToolSpec,
)
from .resilience import AllModelsFailed, RateLimiter, ResilientCaller, RetryPolicy
from .roster import Roster, Route
from .selection import NoRouteError, RouteSelector, estimate_tokens

VIRTUAL_PREFIX = "earnedroute/"
AUTO_MODEL = "earnedroute/auto"
TOKEN_ENV = "EARNEDROUTE_SERVE_TOKEN"
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
VERIFY_MODES = ("off", "heuristic")
DEFAULT_BUDGET_USD = 1.0
REDACTED = "[redacted]"

REFUSAL_PHRASES = (
    "i can't help with",
    "i cannot help with",
    "i can't assist",
    "i cannot assist",
    "i'm sorry, but i can't",
    "i am sorry, but i cannot",
    "i'm unable to help",
    "i am unable to help",
    "i won't be able to help",
    "as an ai language model, i cannot",
)


class ServeConfigError(PolicyError):
    """The `serve` section of policy.yaml is invalid."""


@dataclass(frozen=True)
class ServeConfig:
    default_task_type: str = "reasoning"
    verify: str = "off"
    max_escalations: int = 1
    max_body_bytes: int = 1_000_000
    default_max_tokens: int = 1024
    min_interval_s: Mapping[str, float] = field(default_factory=dict)  # provider key to pacing interval

    @classmethod
    def from_dict(cls, data: Any) -> ServeConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ServeConfigError("'serve' must be a mapping")

        def positive_int(key: str, default: int, minimum: int = 1) -> int:
            value = data.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ServeConfigError(f"'serve.{key}' must be an integer of at least {minimum}")
            return value

        raw_verify = data.get("verify", "off")
        verify = "off" if raw_verify is False else str(raw_verify)  # YAML reads a bare off as false
        if verify not in VERIFY_MODES:
            raise ServeConfigError(f"'serve.verify' must be one of {VERIFY_MODES}")
        pacing = data.get("min_interval_s") or {}
        if not isinstance(pacing, dict) or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 for v in pacing.values()
        ):
            raise ServeConfigError("'serve.min_interval_s' must map provider keys to seconds")
        return cls(
            default_task_type=str(data.get("default_task_type", "reasoning")),
            verify=verify,
            max_escalations=positive_int("max_escalations", 1, 0),
            max_body_bytes=positive_int("max_body_bytes", 1_000_000),
            default_max_tokens=positive_int("default_max_tokens", 1024),
            min_interval_s={str(k): float(v) for k, v in pacing.items()},
        )


def load_serve_config(path: str | Path) -> ServeConfig:
    """Read only the `serve` section of a policy file (the rest is read by load_policy)."""
    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise ServeConfigError(f"{path}: invalid YAML: {' '.join(str(exc).split())}") from exc
    return ServeConfig.from_dict((data or {}).get("serve") if isinstance(data, dict) else None)


class ProxyError(Exception):
    """An error answered to the client: HTTP status, error type, message and optional code."""

    def __init__(self, status: int, message: str, kind: str = "invalid_request_error", code: str | None = None):
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.code = code


@dataclass(frozen=True)
class Call:
    """One client request in internal form."""

    model: str
    messages: tuple[Message, ...]
    system: str | None = None
    tools: tuple[ToolSpec, ...] = ()
    max_tokens: int | None = None  # None: the client set no limit
    temperature: float | None = None
    wants_json: bool = False


@dataclass
class Result:
    response: CompletionResponse
    route: Route
    reason: str
    cost_usd: float
    escalated_from: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)  # failed heuristic rules, in order


def heuristic_failure(response: CompletionResponse, wants_json: bool) -> str | None:
    """The first cheap deterministic rule the reply fails, or None if it passes."""
    text = response.text.strip()
    if response.truncated or response.stop_reason == STOP_MAX_TOKENS:
        return "truncated"
    if response.tool_calls:
        return None
    if not text:
        return "empty"
    head = text[:300].lower().replace("\u2019", "'")
    if any(phrase in head for phrase in REFUSAL_PHRASES):
        return "refusal"
    if wants_json:
        try:
            json.loads(_strip_fence(text))
        except ValueError:
            return "invalid_json"
    return None


def _strip_fence(text: str) -> str:
    if text.startswith("```") and text.endswith("```"):
        body = text[3:-3]
        return body.split("\n", 1)[1] if "\n" in body else body
    return text


def secret_values(roster: Roster, env: Mapping[str, str]) -> list[str]:
    """Key values that must never appear in anything the proxy writes."""
    names = set(LIVE_PROVIDER_ENV.values()) | {r.api_key_env for r in roster.routes if r.api_key_env}
    names.add(TOKEN_ENV)
    return sorted({env[n] for n in names if env.get(n) and len(env[n]) >= 6}, key=len, reverse=True)


class Proxy:
    """Routing, calling, verification, budget and audit, independent of HTTP."""

    def __init__(
        self,
        roster: Roster,
        providers: Mapping[str, Provider],
        *,
        policy: Policy | None = None,
        config: ServeConfig | None = None,
        db_path: str | Path = "earnedroute.db",
        budget_usd: float = DEFAULT_BUDGET_USD,
        mode: str = "live",
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], None] = time.sleep,
        env: Mapping[str, str] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.roster = roster
        self.providers = dict(providers)
        self.policy = policy or Policy()
        self.config = config or ServeConfig()
        if self.config.default_task_type not in roster.task_types:
            raise ServeConfigError(
                f"'serve.default_task_type' {self.config.default_task_type!r} is not one of {list(roster.task_types)}"
            )
        self.db_path = str(db_path)
        self.breaker = BudgetBreaker(budget_usd)
        self.mode = mode
        self.retry = retry or RetryPolicy()
        self.sleep = sleep
        self.rate_limiters = {k: RateLimiter(v) for k, v in self.config.min_interval_s.items()}
        self.secrets = secret_values(roster, os.environ if env is None else env)
        self.run_id = run_id or f"serve-{uuid.uuid4().hex[:8]}"
        self._db_lock = threading.Lock()
        self._budget_lock = threading.Lock()
        self._counter = 0
        with self._memory() as memory:
            memory.start_run(self.run_id, "serve", budget_usd, mode)

    # storage: one short-lived connection per use, so any request thread may write

    def _memory(self) -> Memory:
        return Memory(self.db_path)

    def audit(self, request_id: str, event: str, **data: Any) -> None:
        clean = json.loads(self.redact(json.dumps(data, default=str)))
        with self._db_lock, self._memory() as memory:
            memory.audit(self.run_id, event, request_id, **clean)

    def finish(self) -> None:
        with self._db_lock, self._memory() as memory:
            memory.finish_run(
                self.run_id, "stopped", self.breaker.spent_usd, self.breaker.iterations, self.breaker.tripped
            )

    def redact(self, text: str) -> str:
        for value in self.secrets:
            text = text.replace(value, REDACTED)
        return text

    def next_request_id(self) -> str:
        with self._budget_lock:
            self._counter += 1
            return f"req-{self._counter}"

    # models

    def virtual_models(self) -> list[str]:
        return [AUTO_MODEL] + [VIRTUAL_PREFIX + t for t in self.roster.task_types]

    def model_list(self) -> list[dict[str, Any]]:
        data = [
            {"id": name, "object": "model", "created": 0, "owned_by": "earnedroute"} for name in self.virtual_models()
        ]
        data += [
            {"id": r.name, "object": "model", "created": 0, "owned_by": r.provider}
            for r in self.roster.by_tier()
            if r.enabled
        ]
        return data

    def resolve(self, model: str) -> tuple[str, Route | None]:
        """(task type, explicit route or None) for a model name, or a 404 ProxyError."""
        if model == AUTO_MODEL:
            return self.config.default_task_type, None
        if model.startswith(VIRTUAL_PREFIX) and model[len(VIRTUAL_PREFIX) :] in self.roster.task_types:
            return model[len(VIRTUAL_PREFIX) :], None
        if self.roster.has(model) and self.roster.get(model).enabled:
            route = self.roster.get(model)
            if route.provider_key not in self.providers:
                raise ProxyError(
                    400,
                    f"route '{model}' is in the roster but not configured in {self.mode} mode",
                    code="route_unavailable",
                )
            return self.config.default_task_type, route
        raise ProxyError(
            404,
            f"The model '{model}' does not exist. Use {AUTO_MODEL}, earnedroute/<task type> "
            "or an enabled route name; GET /v1/models lists them.",
            code="model_not_found",
        )

    # calling

    def _selector(self, memory: Memory) -> RouteSelector:
        return RouteSelector(
            self.roster, ledger=Ledger(memory), pins=self.policy.pins, available_providers=self.providers.keys()
        )

    def _call(self, chain: list[Route], call: Call, max_tokens: int, attempts: list[dict]) -> tuple[Route, Any]:
        est_in = estimate_tokens(call.system or "") + sum(estimate_tokens(m.content) for m in call.messages)

        def before_attempt(route: Route) -> None:
            with self._budget_lock:
                self.breaker.check(route.estimate_cost(est_in, max_tokens))
                self.breaker.tick()

        def build(route: Route) -> CompletionRequest:
            last_user = next((m.content for m in reversed(call.messages) if m.role == "user"), "")
            return CompletionRequest(
                model=route.model_id,
                prompt=last_user,
                system=call.system,
                max_tokens=max_tokens,
                temperature=call.temperature,
                timeout_s=route.timeout_s,
                messages=call.messages,
                tools=call.tools,
            )

        caller = ResilientCaller(
            self.providers,
            self.retry,
            sleep=self.sleep,
            rate_limiters=self.rate_limiters,
            on_attempt=lambda a: attempts.append({"route": a.model, "attempt": a.attempt, "outcome": a.outcome}),
        )
        outcome = caller.call(chain, build, before_attempt)
        cost = outcome.route.estimate_cost(outcome.response.input_tokens, outcome.response.output_tokens)
        with self._budget_lock:
            self.breaker.charge(cost)
        return outcome.route, (outcome.response, cost)

    def _call_untruncated(
        self, chain: list[Route], call: Call, attempts: list[dict]
    ) -> tuple[Route, CompletionResponse, float, int]:
        """Call; if the reply was cut off at the server's default limit, retry once with double the limit.

        A limit the client set itself is respected: the cut-off reply is returned as finish_reason length.
        """
        max_tokens = call.max_tokens or self.config.default_max_tokens
        route, (response, cost) = self._call(chain, call, max_tokens, attempts)
        if response.truncated and call.max_tokens is None:
            retry_tokens = min(max_tokens * 2, self.policy.max_output_tokens)
            if retry_tokens > max_tokens:
                route, (response, extra) = self._call([route], call, retry_tokens, attempts)
                cost += extra
                max_tokens = retry_tokens
        return route, response, cost, max_tokens

    def complete(self, call: Call, request_id: str, endpoint: str, stream: bool) -> Result:
        start = time.monotonic()
        attempts: list[dict] = []
        audit: dict[str, Any] = {
            "endpoint": endpoint,
            "model": call.model,
            "stream": stream,
            "messages": len(call.messages),
            "tools": len(call.tools),
        }
        try:
            result = self._complete(call, attempts)
        except ProxyError as exc:
            self.audit(
                request_id,
                "proxy_request",
                **audit,
                status=exc.status,
                error=exc.code or exc.kind,
                attempts=attempts,
                latency_ms=round((time.monotonic() - start) * 1000, 1),
                spent_usd=self.breaker.spent_usd,
            )
            raise
        except Exception:
            self.audit(
                request_id,
                "proxy_request",
                **audit,
                status=500,
                error="internal_error",
                attempts=attempts,
                latency_ms=round((time.monotonic() - start) * 1000, 1),
            )
            raise
        r = result.response
        self.audit(
            request_id,
            "proxy_request",
            **audit,
            status=200,
            route=result.route.name,
            reason=result.reason,
            escalated_from=result.escalated_from,
            checks=result.checks,
            input_tokens=r.input_tokens,
            output_tokens=r.output_tokens,
            cost_usd=result.cost_usd,
            latency_ms=round((time.monotonic() - start) * 1000, 1),
            simulated=r.simulated,
            attempts=attempts,
            spent_usd=self.breaker.spent_usd,
        )
        return result

    def _complete(self, call: Call, attempts: list[dict]) -> Result:
        task_type, explicit = self.resolve(call.model)
        with self._db_lock, self._memory() as memory:
            selector = self._selector(memory)
            if explicit is not None:
                chain, reason = [explicit], "explicit route"
            else:
                try:
                    first, why = selector.choose(task_type)
                except NoRouteError as exc:
                    raise ProxyError(503, str(exc), "server_error", "no_route") from exc
                chain = [first] + [r for r in selector.candidates(task_type, exclude=[first.name])]
                reason = f"{why} for {task_type}"
        try:
            route, response, cost, _ = self._call_untruncated(chain, call, attempts)
        except (BudgetExceeded, IterationLimitReached) as exc:
            raise ProxyError(
                429,
                f"earnedroute server budget: {exc}. No upstream call was made; restart the "
                "server with a larger --budget.",
                "insufficient_quota",
                "budget_exhausted",
            ) from exc
        except AllModelsFailed as exc:
            raise self._failed(exc) from exc
        if route.name != chain[0].name:
            reason += f", failover from {chain[0].name}"
        result = Result(response, route, reason, cost)
        if self.config.verify != "heuristic" or explicit is not None:
            return result
        tried = [route.name]
        for step in range(self.config.max_escalations + 1):
            failure = heuristic_failure(result.response, call.wants_json)
            if failure is None:
                self._grade(result.route, task_type, GOOD)
                return result
            result.checks.append(f"{result.route.name}: {failure}")
            if failure != "truncated":  # a cut-off reply says the limit was small, not that the route is weak
                self._grade(result.route, task_type, BAD)
            if step == self.config.max_escalations:
                return result
            with self._db_lock, self._memory() as memory:
                target = self._selector(memory).escalation(result.route, task_type, exclude=tried)
            if target is None:
                return result
            try:
                route, response, cost, _ = self._call_untruncated([target], call, attempts)
            except (BudgetExceeded, IterationLimitReached, AllModelsFailed):
                return result  # keep the answer already paid for
            tried.append(route.name)
            result = Result(
                response,
                route,
                f"escalated from {result.route.name} ({failure})",
                result.cost_usd + cost,
                result.escalated_from + [result.route.name],
                result.checks,
            )
        return result

    def _grade(self, route: Route, task_type: str, grade: str) -> None:
        with self._db_lock, self._memory() as memory:
            Ledger(memory).record(route.name, task_type, grade, run_id=self.run_id, subtask_id="proxy")

    @staticmethod
    def _failed(exc: AllModelsFailed) -> ProxyError:
        # Only route names and outcome classes, never the upstream error text.
        last: dict[str, str] = {}
        for a in exc.attempts:
            last[a.model] = a.outcome
        detail = ", ".join(f"{name}: {outcome}" for name, outcome in last.items()) or "none"
        status = 429 if last and all(o == "rate_limited" for o in last.values()) else 502
        return ProxyError(
            status, f"all candidate routes failed ({detail}); see the audit trail", "upstream_error", "upstream_failed"
        )


# OpenAI Chat Completions mapping

_FINISH = {STOP_TOOL_USE: "tool_calls", STOP_MAX_TOKENS: "length"}


def _text(content: Any, where: str) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            else:
                kind = part.get("type") if isinstance(part, dict) else type(part).__name__
                raise ProxyError(400, f"{where}: content part type {kind!r} is not supported (text only)")
        return "\n".join(parts)
    raise ProxyError(400, f"{where}: content must be a string or a list of text parts")


def _max_tokens(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProxyError(400, f"'{name}' must be a positive integer")
    return value


def _temperature(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProxyError(400, "'temperature' must be a number")
    return float(value)


def parse_openai(body: Any) -> tuple[Call, bool, bool]:
    """(call, stream, include_usage) from a Chat Completions request body."""
    if not isinstance(body, dict):
        raise ProxyError(400, "request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise ProxyError(400, "'model' is required")
    if body.get("n") not in (None, 1):
        raise ProxyError(400, "'n' other than 1 is not supported")
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise ProxyError(400, "'messages' must be a non-empty list")
    system: list[str] = []
    messages: list[Message] = []
    names: dict[str, str] = {}
    for i, m in enumerate(raw):
        if not isinstance(m, dict):
            raise ProxyError(400, f"messages[{i}] must be an object")
        role = m.get("role")
        if role in ("system", "developer"):
            system.append(_text(m.get("content"), f"messages[{i}]"))
        elif role == "user":
            messages.append(Message("user", _text(m.get("content"), f"messages[{i}]")))
        elif role == "assistant":
            calls = []
            for j, tc in enumerate(m.get("tool_calls") or []):
                fn = tc.get("function") if isinstance(tc, dict) else None
                if not isinstance(fn, dict) or not fn.get("name"):
                    raise ProxyError(400, f"messages[{i}].tool_calls[{j}] needs function.name")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError) as exc:
                    raise ProxyError(400, f"messages[{i}].tool_calls[{j}]: arguments are not valid JSON") from exc
                call_id = str(tc.get("id") or f"call_{i}_{j}")
                names[call_id] = str(fn["name"])
                calls.append(
                    ToolCall(id=call_id, name=str(fn["name"]), arguments=args if isinstance(args, dict) else {})
                )
            messages.append(Message("assistant", _text(m.get("content"), f"messages[{i}]"), tool_calls=tuple(calls)))
        elif role == "tool":
            call_id = m.get("tool_call_id")
            if not call_id:
                raise ProxyError(400, f"messages[{i}]: a tool message needs tool_call_id")
            messages.append(
                Message(
                    "tool",
                    _text(m.get("content"), f"messages[{i}]"),
                    tool_call_id=str(call_id),
                    name=names.get(str(call_id), "tool"),
                )
            )
        else:
            raise ProxyError(400, f"messages[{i}]: role {role!r} is not supported")
    tools = []
    if body.get("tool_choice") != "none":
        for i, t in enumerate(body.get("tools") or []):
            fn = t.get("function") if isinstance(t, dict) and t.get("type", "function") == "function" else None
            if not isinstance(fn, dict) or not fn.get("name"):
                raise ProxyError(400, f"tools[{i}] must be a function tool with a name")
            tools.append(
                ToolSpec(
                    str(fn["name"]),
                    str(fn.get("description", "")),
                    fn.get("parameters") or {"type": "object", "properties": {}},
                )
            )
    limit = _max_tokens(body.get("max_completion_tokens"), "max_completion_tokens")
    if limit is None:
        limit = _max_tokens(body.get("max_tokens"), "max_tokens")
    fmt = body.get("response_format")
    wants_json = isinstance(fmt, dict) and fmt.get("type") in ("json_object", "json_schema")
    stream_options = body.get("stream_options") or {}
    call = Call(
        model=model,
        messages=tuple(messages),
        system="\n\n".join(system) or None,
        tools=tuple(tools),
        max_tokens=limit,
        temperature=_temperature(body.get("temperature")),
        wants_json=wants_json,
    )
    return (
        call,
        bool(body.get("stream")),
        bool(isinstance(stream_options, dict) and stream_options.get("include_usage")),
    )


def openai_response(result: Result, completion_id: str, created: int) -> dict[str, Any]:
    r = result.response
    message: dict[str, Any] = {
        "role": "assistant",
        "content": r.text or (None if r.tool_calls else ""),
        "refusal": None,
    }
    if r.tool_calls:
        message["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
            for c in r.tool_calls
        ]
    finish = "tool_calls" if r.tool_calls else _FINISH.get(r.stop_reason, "stop")
    if r.truncated:
        finish = "length"
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": result.route.name,
        "choices": [{"index": 0, "message": message, "finish_reason": finish, "logprobs": None}],
        "usage": {
            "prompt_tokens": r.input_tokens,
            "completion_tokens": r.output_tokens,
            "total_tokens": r.input_tokens + r.output_tokens,
        },
    }


def openai_stream(payload: dict[str, Any], include_usage: bool) -> list[dict[str, Any]]:
    """Simulated stream: one chunk with the whole message, then the finish chunk (and usage if asked)."""
    base = {k: payload[k] for k in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
    choice = payload["choices"][0]
    message = choice["message"]
    delta: dict[str, Any] = {"role": "assistant", "content": message["content"]}
    if message.get("tool_calls"):
        delta["tool_calls"] = [dict(tc, index=i) for i, tc in enumerate(message["tool_calls"])]
    chunks = [
        base | {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        base | {"choices": [{"index": 0, "delta": {}, "finish_reason": choice["finish_reason"]}]},
    ]
    if include_usage:
        chunks.append(base | {"choices": [], "usage": payload["usage"]})
    return chunks


def openai_error(exc: ProxyError) -> dict[str, Any]:
    return {"error": {"message": str(exc), "type": exc.kind, "param": None, "code": exc.code}}


# Anthropic Messages mapping

_ANTHROPIC_STOP = {STOP_TOOL_USE: "tool_use", STOP_MAX_TOKENS: "max_tokens"}


def _blocks(content: Any, where: str) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list) and all(isinstance(b, dict) for b in content):
        return content
    raise ProxyError(400, f"{where}: content must be a string or a list of content blocks")


def parse_anthropic(body: Any) -> tuple[Call, bool]:
    if not isinstance(body, dict):
        raise ProxyError(400, "request body must be a JSON object")
    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise ProxyError(400, "'model' is required")
    limit = _max_tokens(body.get("max_tokens"), "max_tokens")
    if limit is None:
        raise ProxyError(400, "'max_tokens' is required")
    raw = body.get("messages")
    if not isinstance(raw, list) or not raw:
        raise ProxyError(400, "'messages' must be a non-empty list")
    system = body.get("system")
    if isinstance(system, list):
        system = _text([b for b in system if isinstance(b, dict) and b.get("type") == "text"], "system")
    elif system is not None and not isinstance(system, str):
        raise ProxyError(400, "'system' must be a string or a list of text blocks")
    names: dict[str, str] = {}
    messages: list[Message] = []
    for i, m in enumerate(raw):
        role = m.get("role") if isinstance(m, dict) else None
        if role not in ("user", "assistant"):
            raise ProxyError(400, f"messages[{i}]: role must be user or assistant")
        texts, calls = [], []
        for j, block in enumerate(_blocks(m.get("content"), f"messages[{i}]")):
            kind = block.get("type")
            if kind == "text":
                texts.append(str(block.get("text", "")))
            elif kind == "tool_use" and role == "assistant":
                names[str(block.get("id"))] = str(block.get("name"))
                calls.append(
                    ToolCall(
                        id=str(block.get("id")), name=str(block.get("name")), arguments=dict(block.get("input") or {})
                    )
                )
            elif kind == "tool_result" and role == "user":
                call_id = str(block.get("tool_use_id"))
                content = block.get("content")
                text = (
                    _text([b for b in content if b.get("type") == "text"], f"messages[{i}].content[{j}]")
                    if isinstance(content, list)
                    else _text(content, f"messages[{i}].content[{j}]")
                )
                messages.append(
                    Message(
                        "tool",
                        text,
                        tool_call_id=call_id,
                        name=names.get(call_id, "tool"),
                        is_error=bool(block.get("is_error")),
                    )
                )
            else:
                raise ProxyError(400, f"messages[{i}].content[{j}]: block type {kind!r} is not supported")
        if texts or calls or role == "assistant":
            messages.append(Message(role, "\n".join(texts), tool_calls=tuple(calls)))
    tools = []
    for i, t in enumerate(body.get("tools") or []):
        if not isinstance(t, dict) or not t.get("name"):
            raise ProxyError(400, f"tools[{i}] needs a name")
        tools.append(
            ToolSpec(
                str(t["name"]),
                str(t.get("description", "")),
                t.get("input_schema") or {"type": "object", "properties": {}},
            )
        )
    if (body.get("tool_choice") or {}).get("type") == "none":
        tools = []
    call = Call(
        model=model,
        messages=tuple(messages),
        system=system or None,
        tools=tuple(tools),
        max_tokens=limit,
        temperature=_temperature(body.get("temperature")),
    )
    return call, bool(body.get("stream"))


def anthropic_response(result: Result, message_id: str) -> dict[str, Any]:
    r = result.response
    content: list[dict[str, Any]] = [{"type": "text", "text": r.text}] if r.text else []
    content += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in r.tool_calls]
    stop = "tool_use" if r.tool_calls else _ANTHROPIC_STOP.get(r.stop_reason, "end_turn")
    if r.truncated:
        stop = "max_tokens"
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": result.route.name,
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": r.input_tokens, "output_tokens": r.output_tokens},
    }


def anthropic_stream(payload: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    start = dict(
        payload,
        content=[],
        stop_reason=None,
        usage={"input_tokens": payload["usage"]["input_tokens"], "output_tokens": 0},
    )
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"type": "message_start", "message": start})]
    for i, block in enumerate(payload["content"]):
        if block["type"] == "text":
            opened, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": block["text"]}
        else:
            opened = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
        events += [
            ("content_block_start", {"type": "content_block_start", "index": i, "content_block": opened}),
            ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
            ("content_block_stop", {"type": "content_block_stop", "index": i}),
        ]
    events += [
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": payload["stop_reason"], "stop_sequence": None},
                "usage": {"output_tokens": payload["usage"]["output_tokens"]},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return events


_ANTHROPIC_ERROR = {
    400: "invalid_request_error",
    401: "authentication_error",
    404: "not_found_error",
    411: "invalid_request_error",
    413: "request_too_large",
    429: "rate_limit_error",
    502: "api_error",
    503: "overloaded_error",
}


def anthropic_error(exc: ProxyError) -> dict[str, Any]:
    return {"type": "error", "error": {"type": _ANTHROPIC_ERROR.get(exc.status, "api_error"), "message": str(exc)}}


# HTTP


def is_local(host: str) -> bool:
    return host in LOCAL_HOSTS


class Handler(BaseHTTPRequestHandler):
    server_version = "earnedroute"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    proxy: Proxy
    token: str | None
    quiet: bool = False

    def version_string(self) -> str:
        return "earnedroute"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - signature from the base class
        if not self.quiet:  # method, path and status only: never bodies or headers
            sys.stderr.write(self.proxy.redact(f"{self.address_string()} {format % args}") + "\n")

    def _send(self, status: int, payload: Any, headers: Mapping[str, str] | None = None) -> None:
        data = self.proxy.redact(json.dumps(payload)).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _send_sse(self, events: list[tuple[str | None, Any]], headers: Mapping[str, str]) -> None:
        parts = []
        for name, data in events:
            text = data if isinstance(data, str) else json.dumps(data)
            parts.append((f"event: {name}\n" if name else "") + f"data: {text}\n\n")
        body = self.proxy.redact("".join(parts)).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("content-length", str(len(body)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self) -> bool:
        if not self.token:
            return True
        auth = self.headers.get("authorization", "")
        given = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("x-api-key", "")
        return hmac.compare_digest(given.encode("utf-8"), self.token.encode("utf-8"))

    def _error(self, exc: ProxyError, anthropic: bool) -> None:
        self._send(exc.status, anthropic_error(exc) if anthropic else openai_error(exc))

    def _dashboard(self) -> None:
        secrets = self.proxy.secrets + ([self.token] if self.token else [])
        handle_dashboard(
            self, DashboardData(self.proxy.db_path, secrets, live=self.proxy), self.token, self.proxy.redact
        )

    def _other_method(self) -> None:
        if is_dashboard_path(self.path.split("?", 1)[0]):
            self._dashboard()
        else:
            self.send_error(501, f"Unsupported method ({self.command!r})")

    do_PUT = do_DELETE = do_PATCH = _other_method  # noqa: N815 - names from the base class

    def do_GET(self) -> None:  # noqa: N802 - name from the base class
        path = self.path.split("?", 1)[0]
        if is_dashboard_path(path):  # read-only dashboard (dashboard.py, docs/dashboard.md)
            self._dashboard()
            return
        if path == "/healthz":
            self._send(
                200,
                {
                    "status": "ok",
                    "run_id": self.proxy.run_id,
                    "mode": self.proxy.mode,
                    "budget_left_usd": round(self.proxy.breaker.remaining_usd, 6),
                },
            )
        elif not self._authorised():
            self._error(
                ProxyError(401, "missing or wrong access token", "authentication_error", "invalid_api_key"), False
            )
        elif path in ("/v1/models", "/models"):
            self._send(200, {"object": "list", "data": self.proxy.model_list()})
        else:
            self._error(ProxyError(404, f"no endpoint GET {path}", code="not_found"), False)

    def do_POST(self) -> None:  # noqa: N802 - name from the base class
        path = self.path.split("?", 1)[0]
        if is_dashboard_path(path):
            self._dashboard()  # answers 405: the dashboard is GET only
            return
        anthropic = path in ("/v1/messages", "/messages")
        if path not in ("/v1/chat/completions", "/chat/completions") and not anthropic:
            self.close_connection = True
            self._error(ProxyError(404, f"no endpoint POST {path}", code="not_found"), anthropic)
            return
        request_id = self.proxy.next_request_id()
        try:
            if not self._authorised():
                self.close_connection = True
                self.proxy.audit(request_id, "proxy_request", endpoint=path, status=401, error="unauthorised")
                raise ProxyError(401, "missing or wrong access token", "authentication_error", "invalid_api_key")
            body = self._read_body(request_id, path)
            self._handle(path, body, anthropic, request_id)
        except ProxyError as exc:
            self._error(exc, anthropic)
        except Exception as exc:  # noqa: BLE001 - never a stack trace to the client
            sys.stderr.write(f"earnedroute serve: internal error in {request_id}: {type(exc).__name__}\n")
            self._error(
                ProxyError(
                    500, "internal error in the earnedroute proxy; see the server log", "server_error", "internal_error"
                ),
                anthropic,
            )

    def _read_body(self, request_id: str, path: str) -> Any:
        limit = self.proxy.config.max_body_bytes
        length = self.headers.get("content-length")
        if self.headers.get("transfer-encoding") or length is None or not length.isdigit():
            self.close_connection = True
            raise ProxyError(411, "a content-length header is required", code="length_required")
        if int(length) > limit:
            self.close_connection = True
            self.proxy.audit(
                request_id, "proxy_request", endpoint=path, status=413, error="body_too_large", body_bytes=int(length)
            )
            raise ProxyError(
                413, f"request body of {length} bytes is over the limit of {limit} bytes", code="body_too_large"
            )
        raw = self.rfile.read(int(length))
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ProxyError(400, "request body is not valid JSON", code="invalid_json") from exc

    def _handle(self, path: str, body: Any, anthropic: bool, request_id: str) -> None:
        if anthropic:
            call, stream = parse_anthropic(body)
            include_usage = False
        else:
            call, stream, include_usage = parse_openai(body)
        result = self.proxy.complete(call, request_id, path, stream)
        headers = {
            "x-earnedroute-route": result.route.name,
            "x-earnedroute-reason": result.reason,
            "x-earnedroute-cost-usd": f"{result.cost_usd:.6f}",
            "x-earnedroute-escalated": "true" if result.escalated_from else "false",
            "x-earnedroute-request-id": request_id,
        }
        ident = uuid.uuid4().hex[:24]
        if anthropic:
            payload = anthropic_response(result, f"msg_{ident}")
            if stream:
                self._send_sse(list(anthropic_stream(payload)), headers)
            else:
                self._send(200, payload, headers)
            return
        payload = openai_response(result, f"chatcmpl-{ident}", int(time.time()))
        if stream:
            events: list[tuple[str | None, Any]] = [(None, c) for c in openai_stream(payload, include_usage)]
            self._send_sse(events + [(None, "[DONE]")], headers)
        else:
            self._send(200, payload, headers)


def make_server(
    proxy: Proxy, host: str = "127.0.0.1", port: int = 8787, *, token: str | None = None, quiet: bool = False
) -> ThreadingHTTPServer:
    """Build (not start) the HTTP server. A non-local host needs a token."""
    if not is_local(host) and not token:
        raise ServeConfigError(f"binding to {host} needs an access token: set {TOKEN_ENV}")
    handler = type("BoundHandler", (Handler,), {"proxy": proxy, "token": token or None, "quiet": quiet})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
