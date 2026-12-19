"""Ollama local chat API over raw HTTP. No API key is needed."""

from __future__ import annotations

import os
from typing import Any

import httpx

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
from .openai import openai_tools, parse_arguments

_STOP = {"stop": STOP_END, "length": STOP_MAX_TOKENS, None: STOP_END}

DEFAULT_OLLAMA_URL = "http://localhost:11434"


def normalise_host(value: str) -> str:
    return value if "://" in value else f"http://{value}"


class OllamaProvider(HTTPProvider):
    name = "ollama"
    api_key_env = None

    def __init__(
        self,
        *,
        base_url: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 120.0,
    ) -> None:
        if base_url is None:
            base_url = os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_URL
        super().__init__(api_key=None, base_url=normalise_host(base_url), client=client, timeout=timeout)

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for m in request.conversation():
            if m.role == "tool":
                messages.append({"role": "tool", "content": m.content, "tool_name": m.name or ""})
            elif m.role == "assistant" and m.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": m.content,
                        "tool_calls": [{"function": {"name": c.name, "arguments": c.arguments}} for c in m.tool_calls],
                    }
                )
            else:
                messages.append({"role": "assistant" if m.role == "assistant" else "user", "content": m.content})
        options: dict[str, Any] = {"num_predict": request.max_tokens}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        body: dict[str, Any] = {"model": request.model, "messages": messages, "stream": False, "options": options}
        if request.effort is not None:
            # /api/chat think: a boolean or a level, https://docs.ollama.com/api/chat
            body["think"] = request.effort
        if request.tools:
            body["tools"] = openai_tools(request)
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        data, latency = self._post(
            f"{self.base_url}/api/chat",
            payload=self.build_payload(request),
            headers={"content-type": "application/json"},
            timeout=request.timeout_s,
        )
        return self.parse_response(data, request, latency)

    def parse_response(self, data: Any, request: CompletionRequest, latency_ms: float = 0.0) -> CompletionResponse:
        try:
            message = data["message"]
            calls = []
            for i, item in enumerate(message.get("tool_calls") or []):
                function = item["function"]
                args, error = parse_arguments(function.get("arguments"))
                calls.append(
                    ToolCall(
                        id=str(item.get("id") or f"call_{i}"), name=str(function["name"]), arguments=args, error=error
                    )
                )
            stop = _STOP.get(data.get("done_reason"), STOP_OTHER)
            if calls and stop == STOP_END:
                stop = STOP_TOOL_USE
            return CompletionResponse(
                text=message.get("content", ""),
                model=data.get("model", request.model),
                input_tokens=int(data.get("prompt_eval_count", 0)),
                output_tokens=int(data.get("eval_count", 0)),
                latency_ms=latency_ms,
                truncated=data.get("done_reason") == "length",
                tool_calls=tuple(calls),
                stop_reason=stop,
                raw=data,
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
