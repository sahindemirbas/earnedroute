"""Anthropic Messages API over raw HTTP, with native tool use."""

from __future__ import annotations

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
    "end_turn": STOP_END,
    "stop_sequence": STOP_END,
    "tool_use": STOP_TOOL_USE,
    "max_tokens": STOP_MAX_TOKENS,
    None: STOP_END,
}


def anthropic_messages(request: CompletionRequest) -> list[dict[str, Any]]:
    """Map the conversation onto Messages API turns. Consecutive tool results share one user turn."""
    out: list[dict[str, Any]] = []
    for m in request.conversation():
        if m.role == "tool":
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
            if m.is_error:
                block["is_error"] = True
            last = out[-1] if out else None
            if (
                last
                and last["role"] == "user"
                and isinstance(last["content"], list)
                and all(b.get("type") == "tool_result" for b in last["content"])
            ):
                last["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        elif m.role == "assistant":
            if m.tool_calls:
                blocks: list[dict[str, Any]] = [{"type": "text", "text": m.content}] if m.content else []
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments} for c in m.tool_calls]
                out.append({"role": "assistant", "content": blocks})
            else:
                out.append({"role": "assistant", "content": m.content})
        else:
            out.append({"role": "user", "content": m.content})
    return out


class AnthropicProvider(HTTPProvider):
    name = "anthropic"
    default_base_url = "https://api.anthropic.com"
    api_key_env = "ANTHROPIC_API_KEY"
    api_version = "2023-06-01"

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": anthropic_messages(request),
        }
        if request.system:
            body["system"] = request.system
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.effort is not None:
            # Messages API effort parameter: https://platform.claude.com/docs/en/build-with-claude/effort
            body["output_config"] = {"effort": request.effort}
        if request.tools:
            body["tools"] = [
                {"name": t.name, "description": t.description, "input_schema": t.parameters} for t in request.tools
            ]
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        headers = {
            "x-api-key": self._require_key(),
            "anthropic-version": self.api_version,
            "content-type": "application/json",
        }
        data, latency = self._post(
            f"{self.base_url}/v1/messages",
            payload=self.build_payload(request),
            headers=headers,
            timeout=request.timeout_s,
        )
        return self.parse_response(data, request, latency)

    def parse_response(self, data: Any, request: CompletionRequest, latency_ms: float = 0.0) -> CompletionResponse:
        try:
            blocks = data["content"]
            text = "".join(block.get("text", "") for block in blocks if block.get("type") == "text")
            calls = []
            for block in blocks:
                if block.get("type") != "tool_use":
                    continue
                args = block.get("input")
                calls.append(
                    ToolCall(
                        id=str(block["id"]),
                        name=str(block["name"]),
                        arguments=args if isinstance(args, dict) else {},
                        error=None if isinstance(args, dict) else "tool input was not a JSON object",
                    )
                )
            usage = data.get("usage") or {}
            stop = _STOP.get(data.get("stop_reason"), STOP_OTHER)
            if calls and stop == STOP_END:
                stop = STOP_TOOL_USE
            return CompletionResponse(
                text=text,
                model=data.get("model", request.model),
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                latency_ms=latency_ms,
                truncated=data.get("stop_reason") == "max_tokens",
                tool_calls=tuple(calls),
                stop_reason=stop,
                raw=data,
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
