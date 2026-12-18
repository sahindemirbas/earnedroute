"""Google Gemini generateContent API over raw HTTP."""

from __future__ import annotations

from typing import Any

from ._http import HTTPProvider, shape_error
from .base import CompletionRequest, CompletionResponse


class GeminiProvider(HTTPProvider):
    name = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com"
    api_key_env = "GEMINI_API_KEY"

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        config: dict[str, Any] = {"maxOutputTokens": request.max_tokens}
        if request.temperature is not None:
            config["temperature"] = request.temperature
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": config,
        }
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        headers = {"x-goog-api-key": self._require_key(), "content-type": "application/json"}
        url = f"{self.base_url}/v1beta/models/{request.model}:generateContent"
        data, latency = self._post(url, payload=self.build_payload(request), headers=headers, timeout=request.timeout_s)
        return self.parse_response(data, request, latency)

    def parse_response(
        self, data: Any, request: CompletionRequest, latency_ms: float = 0.0
    ) -> CompletionResponse:
        try:
            candidate = data["candidates"][0]
            parts = (candidate.get("content") or {}).get("parts", [])
            text = "".join(part.get("text", "") for part in parts)
            usage = data.get("usageMetadata") or {}
            # Thinking tokens are billed as output, so they count towards output_tokens.
            output_tokens = int(usage.get("candidatesTokenCount", 0)) + int(
                usage.get("thoughtsTokenCount", 0)
            )
            return CompletionResponse(
                text=text,
                model=data.get("modelVersion", request.model),
                input_tokens=int(usage.get("promptTokenCount", 0)),
                output_tokens=output_tokens,
                latency_ms=latency_ms,
                truncated=candidate.get("finishReason") == "MAX_TOKENS",
                raw=data,
            )
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
