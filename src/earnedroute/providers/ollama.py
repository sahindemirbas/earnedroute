"""Ollama local chat API over raw HTTP. No API key is needed."""

from __future__ import annotations

import os
from typing import Any

import httpx

from ._http import HTTPProvider, shape_error
from .base import CompletionRequest, CompletionResponse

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
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        messages.append({"role": "user", "content": request.prompt})
        options: dict[str, Any] = {"num_predict": request.max_tokens}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        return {"model": request.model, "messages": messages, "stream": False, "options": options}

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        data, latency = self._post(
            f"{self.base_url}/api/chat",
            payload=self.build_payload(request),
            headers={"content-type": "application/json"}, timeout=request.timeout_s)
        return self.parse_response(data, request, latency)

    def parse_response(
        self, data: Any, request: CompletionRequest, latency_ms: float = 0.0
    ) -> CompletionResponse:
        try:
            return CompletionResponse(
                text=data["message"].get("content", ""),
                model=data.get("model", request.model),
                input_tokens=int(data.get("prompt_eval_count", 0)),
                output_tokens=int(data.get("eval_count", 0)),
                latency_ms=latency_ms,
                truncated=data.get("done_reason") == "length",
                raw=data,
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
