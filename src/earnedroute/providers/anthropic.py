"""Anthropic Messages API over raw HTTP."""

from __future__ import annotations

from typing import Any

from ._http import HTTPProvider, shape_error
from .base import CompletionRequest, CompletionResponse


class AnthropicProvider(HTTPProvider):
    name = "anthropic"
    default_base_url = "https://api.anthropic.com"
    api_key_env = "ANTHROPIC_API_KEY"
    api_version = "2023-06-01"

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": "user", "content": request.prompt}],
        }
        if request.system:
            body["system"] = request.system
        if request.temperature is not None:
            body["temperature"] = request.temperature
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        headers = {
            "x-api-key": self._require_key(),
            "anthropic-version": self.api_version,
            "content-type": "application/json",
        }
        data, latency = self._post(
            f"{self.base_url}/v1/messages", payload=self.build_payload(request), headers=headers,
            timeout=request.timeout_s)
        return self.parse_response(data, request, latency)

    def parse_response(
        self, data: Any, request: CompletionRequest, latency_ms: float = 0.0
    ) -> CompletionResponse:
        try:
            text = "".join(
                block.get("text", "") for block in data["content"] if block.get("type") == "text"
            )
            usage = data.get("usage") or {}
            return CompletionResponse(
                text=text,
                model=data.get("model", request.model),
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                latency_ms=latency_ms,
                truncated=data.get("stop_reason") == "max_tokens",
                raw=data,
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
