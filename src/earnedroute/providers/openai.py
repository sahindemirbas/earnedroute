"""OpenAI Chat Completions API over raw HTTP, with native tool calling."""

from __future__ import annotations

import json
from typing import Any

from ._http import HTTPProvider, shape_error
from .base import (
    STOP_END,
    STOP_MAX_TOKENS,
    STOP_OTHER,
    STOP_TOOL_USE,
    CompletionRequest,
    CompletionResponse,
    ToolCall,
)

_STOP = {
    "stop": STOP_END,
    "tool_calls": STOP_TOOL_USE,
    "function_call": STOP_TOOL_USE,
    "length": STOP_MAX_TOKENS,
    None: STOP_END,
}


def openai_messages(request: CompletionRequest) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if request.system:
        messages.append({"role": "system", "content": request.system})
    for m in request.conversation():
        if m.role == "tool":
            messages.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
        elif m.role == "assistant" and m.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": m.content or None,
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                        }
                        for c in m.tool_calls
                    ],
                }
            )
        else:
            messages.append({"role": "assistant" if m.role == "assistant" else "user", "content": m.content})
    return messages


def openai_tools(request: CompletionRequest) -> list[dict[str, Any]]:
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
        for t in request.tools
    ]


def parse_arguments(raw: Any) -> tuple[dict[str, Any], str | None]:
    """Tool arguments arrive as a JSON string (OpenAI) or an object (Ollama)."""
    if isinstance(raw, dict):
        return raw, None
    if raw is None or raw == "":
        return {}, None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return {}, f"tool arguments were not valid JSON ({exc}); send a JSON object"
    if not isinstance(value, dict):
        return {}, "tool arguments must be a JSON object"
    return value, None


class OpenAIProvider(HTTPProvider):
    name = "openai"
    default_base_url = "https://api.openai.com"
    api_key_env = "OPENAI_API_KEY"

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": openai_messages(request),
            "max_completion_tokens": request.max_tokens,
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.effort is not None:
            # Chat Completions reasoning_effort: https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create/
            body["reasoning_effort"] = request.effort
        if request.tools:
            body["tools"] = openai_tools(request)
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        headers = {
            "authorization": f"Bearer {self._require_key()}",
            "content-type": "application/json",
        }
        data, latency = self._post(
            f"{self.base_url}/v1/chat/completions",
            payload=self.build_payload(request),
            headers=headers,
            timeout=request.timeout_s,
        )
        return self.parse_response(data, request, latency)

    def parse_response(self, data: Any, request: CompletionRequest, latency_ms: float = 0.0) -> CompletionResponse:
        try:
            choice = data["choices"][0]
            message = choice["message"]
            calls = []
            for i, item in enumerate(message.get("tool_calls") or []):
                function = item["function"]
                args, error = parse_arguments(function.get("arguments"))
                calls.append(
                    ToolCall(
                        id=str(item.get("id") or f"call_{i}"), name=str(function["name"]), arguments=args, error=error
                    )
                )
            usage = data.get("usage") or {}
            reason = choice.get("finish_reason")
            stop = _STOP.get(reason, STOP_OTHER)
            if calls and stop == STOP_END:
                stop = STOP_TOOL_USE
            return CompletionResponse(
                text=message.get("content") or "",
                model=data.get("model", request.model),
                input_tokens=int(usage.get("prompt_tokens", 0)),
                output_tokens=int(usage.get("completion_tokens", 0)),
                latency_ms=latency_ms,
                truncated=reason == "length",
                tool_calls=tuple(calls),
                stop_reason=stop,
                raw=data,
            )
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc


class OpenAICompatibleProvider(OpenAIProvider):
    """Any endpoint that speaks the OpenAI Chat Completions shape: hosted gateways, local servers.

    The route sets base_url and, if the endpoint needs one, api_key_env. Tested
    only against hand-written request and response shapes.
    """

    name = "openai_compatible"
    default_base_url = ""
    api_key_env = ""

    def _require_key(self) -> str:
        return self.api_key or "not-needed"  # many local servers accept any token

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body = super().build_payload(request)
        body["max_tokens"] = body.pop("max_completion_tokens")  # the older field is the widely supported one
        return body
