"""GPT models through a ChatGPT subscription: the Codex backend (Responses API) with the Codex CLI's login."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from typing import Any

import httpx

from ._http import parse_retry_after
from ._oauth import read_codex_login, scrub
from .base import (
    STOP_END,
    STOP_MAX_TOKENS,
    STOP_TOOL_USE,
    AuthError,
    CompletionRequest,
    CompletionResponse,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
    ToolCall,
)
from .openai import parse_arguments

CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
DEFAULT_INSTRUCTIONS = "You are a helpful assistant. Follow the user's instructions exactly."


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("earnedroute")
    except Exception:  # noqa: BLE001 - not installed as a distribution
        return "dev"


def codex_input(request: CompletionRequest) -> list[dict[str, Any]]:
    """Map the conversation onto Responses API input items."""
    items: list[dict[str, Any]] = []
    for m in request.conversation():
        if m.role == "tool":
            items.append({"type": "function_call_output", "call_id": m.tool_call_id, "output": m.content})
        elif m.role == "assistant":
            if m.content:
                items.append({"role": "assistant", "content": [{"type": "output_text", "text": m.content}]})
            items += [
                {"type": "function_call", "call_id": c.id, "name": c.name, "arguments": json.dumps(c.arguments)}
                for c in m.tool_calls
            ]
        else:
            items.append({"role": "user", "content": [{"type": "input_text", "text": m.content}]})
    return items


class OpenAICodexProvider(Provider):
    """POSTs to chatgpt.com/backend-api/codex/responses (streamed, store=false).

    The backend ignores max_output_tokens and temperature, so they are not sent.
    """

    name = "openai-codex"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.env = os.environ if env is None else env
        self.base_url = (base_url or CODEX_BASE_URL).rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "instructions": request.system or DEFAULT_INSTRUCTIONS,
            "input": codex_input(request),
            "store": False,
            "stream": True,
        }
        if request.effort is not None:
            body["reasoning"] = {"effort": request.effort}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                    "strict": False,
                }
                for t in request.tools
            ]
            body["tool_choice"] = "auto"
            body["parallel_tool_calls"] = True
        return body

    def headers(self, token: str, account_id: str) -> dict[str, str]:
        headers = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
            "accept": "text/event-stream",
            "originator": "earnedroute",
            "user-agent": f"earnedroute/{_version()}",
        }
        if account_id:
            headers["chatgpt-account-id"] = account_id
        return headers

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        login = read_codex_login(self.env)
        token = login.access_token
        kwargs: dict[str, Any] = {} if request.timeout_s is None else {"timeout": request.timeout_s}
        start = time.perf_counter()
        try:
            with self._client.stream(
                "POST",
                f"{self.base_url}/responses",
                json=self.build_payload(request),
                headers=self.headers(token, login.account_id),
                **kwargs,
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    self._raise_http(response, token)
                events = [line for line in response.iter_lines()]
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"{self.name}: request timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderError(scrub(f"{self.name}: transport error: {exc}", token), retryable=True) from exc
        latency = (time.perf_counter() - start) * 1000.0
        data = self.collect(events, token)
        return self.parse_response(data, request, latency)

    def _raise_http(self, response: httpx.Response, token: str) -> None:
        code = response.status_code
        message = scrub(f"{self.name}: HTTP {code}: {response.text[:300]}", token)
        if code == 429:
            raise RateLimitError(message, retry_after=parse_retry_after(response.headers.get("retry-after")))
        if code in (401, 403):
            raise AuthError(
                message + " (the ChatGPT plan may not include Codex, or the login is stale)", status_code=code
            )
        raise ProviderError(message, status_code=code, retryable=code == 408 or code >= 500)

    def collect(self, lines: list[str], token: str = "") -> dict[str, Any]:
        """Fold the server-sent events into the final response object."""
        final: dict[str, Any] | None = None
        done_items: list[dict[str, Any]] = []
        for line in lines:
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except ValueError:
                continue
            kind = event.get("type", "")
            if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
                done_items.append(event["item"])
            elif kind in ("response.completed", "response.incomplete"):
                final = event.get("response") or {}
            elif kind in ("response.failed", "error"):
                err = (event.get("response") or {}).get("error") or event.get("error") or event
                text = err.get("message", json.dumps(err)) if isinstance(err, dict) else str(err)
                raise ProviderError(scrub(f"{self.name}: {text}"[:400], token))
        if final is None:
            raise ProviderError(f"{self.name}: stream ended without a completed response", retryable=True)
        if not final.get("output") and done_items:
            final = {**final, "output": done_items}
        return final

    def parse_response(
        self, data: dict[str, Any], request: CompletionRequest, latency_ms: float = 0.0
    ) -> CompletionResponse:
        texts: list[str] = []
        calls: list[ToolCall] = []
        for item in data.get("output") or []:
            if item.get("type") == "message":
                texts += [c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text"]
            elif item.get("type") == "function_call":
                args, error = parse_arguments(item.get("arguments"))
                calls.append(
                    ToolCall(
                        id=str(item.get("call_id") or item.get("id")),
                        name=str(item.get("name")),
                        arguments=args,
                        error=error,
                    )
                )
        usage = data.get("usage") or {}
        truncated = (
            data.get("status") == "incomplete"
            and (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens"
        )
        stop = STOP_TOOL_USE if calls else (STOP_MAX_TOKENS if truncated else STOP_END)
        return CompletionResponse(
            text="".join(texts),
            model=data.get("model", request.model),
            input_tokens=int(usage.get("input_tokens", 0) or 0),
            output_tokens=int(usage.get("output_tokens", 0) or 0),
            latency_ms=latency_ms,
            truncated=truncated,
            tool_calls=tuple(calls),
            stop_reason=stop,
            raw=data,
        )
