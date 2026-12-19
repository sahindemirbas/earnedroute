"""Google Gemini generateContent API over raw HTTP, with function calling."""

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

_STOP = {"STOP": STOP_END, "MAX_TOKENS": STOP_MAX_TOKENS, None: STOP_END}


def gemini_contents(request: CompletionRequest) -> list[dict[str, Any]]:
    """Map the conversation onto contents. Function results go back as user turns with
    functionResponse parts; a thought signature the model sent is echoed on its functionCall part."""
    contents: list[dict[str, Any]] = []
    vendor_ids: dict[str, str] = {}
    for m in request.conversation():
        if m.role == "tool":
            response: dict[str, Any] = {
                "name": m.name or "",
                "response": {"error" if m.is_error else "result": m.content},
            }
            if m.tool_call_id in vendor_ids:
                response["id"] = vendor_ids[m.tool_call_id]
            part = {"functionResponse": response}
            last = contents[-1] if contents else None
            if last and last["role"] == "user" and all("functionResponse" in p for p in last["parts"]):
                last["parts"].append(part)
            else:
                contents.append({"role": "user", "parts": [part]})
        elif m.role == "assistant":
            parts: list[dict[str, Any]] = [{"text": m.content}] if m.content else []
            for c in m.tool_calls:
                call: dict[str, Any] = {"name": c.name, "args": c.arguments}
                if c.extra.get("gemini_id"):
                    call["id"] = c.extra["gemini_id"]
                    vendor_ids[c.id] = c.extra["gemini_id"]
                fc_part: dict[str, Any] = {"functionCall": call}
                if c.extra.get("thoughtSignature"):
                    fc_part["thoughtSignature"] = c.extra["thoughtSignature"]
                parts.append(fc_part)
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
        else:
            contents.append({"role": "user", "parts": [{"text": m.content}]})
    return contents


class GeminiProvider(HTTPProvider):
    name = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com"
    api_key_env = "GEMINI_API_KEY"

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        config: dict[str, Any] = {"maxOutputTokens": request.max_tokens}
        if request.temperature is not None:
            config["temperature"] = request.temperature
        if request.effort is not None:
            # thinkingConfig.thinkingLevel: https://ai.google.dev/gemini-api/docs/generate-content/thinking
            config["thinkingConfig"] = {"thinkingLevel": request.effort}
        body: dict[str, Any] = {
            "contents": gemini_contents(request),
            "generationConfig": config,
        }
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        if request.tools:
            body["tools"] = [
                {
                    "functionDeclarations": [
                        {"name": t.name, "description": t.description, "parameters": t.parameters}
                        for t in request.tools
                    ]
                }
            ]
        return body

    def endpoint(self, model: str) -> str:
        """Return the generateContent URL for a model.

        The Gemini API serves models under /v1beta/models. Vertex AI serves the same request
        and response shapes under a project path, so a base_url that already ends in
        .../publishers/google is used as given.
        """
        base = self.base_url.rstrip("/")
        if base.endswith("/publishers/google"):
            return f"{base}/models/{model}:generateContent"
        return f"{base}/v1beta/models/{model}:generateContent"

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        headers = {"x-goog-api-key": self._require_key(), "content-type": "application/json"}
        url = self.endpoint(request.model)
        data, latency = self._post(url, payload=self.build_payload(request), headers=headers, timeout=request.timeout_s)
        return self.parse_response(data, request, latency)

    def parse_response(self, data: Any, request: CompletionRequest, latency_ms: float = 0.0) -> CompletionResponse:
        try:
            candidate = data["candidates"][0]
            parts = (candidate.get("content") or {}).get("parts", [])
            text = "".join(part.get("text", "") for part in parts)
            calls = []
            for part in parts:
                fc = part.get("functionCall")
                if fc is None:
                    continue
                args = fc.get("args") or {}
                extra = {}
                if part.get("thoughtSignature"):
                    extra["thoughtSignature"] = part["thoughtSignature"]
                if fc.get("id"):
                    extra["gemini_id"] = str(fc["id"])
                calls.append(
                    ToolCall(
                        id=str(fc.get("id") or f"call_{len(calls)}"),
                        name=str(fc["name"]),
                        arguments=args if isinstance(args, dict) else {},
                        error=None if isinstance(args, dict) else "function args were not an object",
                        extra=extra,
                    )
                )
            usage = data.get("usageMetadata") or {}
            # Thinking tokens are billed as output, so they count towards output_tokens.
            output_tokens = int(usage.get("candidatesTokenCount", 0)) + int(usage.get("thoughtsTokenCount", 0))
            reason = candidate.get("finishReason")
            stop = _STOP.get(reason, STOP_OTHER)
            if calls and stop == STOP_END:
                stop = STOP_TOOL_USE
            return CompletionResponse(
                text=text,
                model=data.get("modelVersion", request.model),
                input_tokens=int(usage.get("promptTokenCount", 0)),
                output_tokens=output_tokens,
                latency_ms=latency_ms,
                truncated=reason == "MAX_TOKENS",
                tool_calls=tuple(calls),
                stop_reason=stop,
                raw=data,
            )
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise shape_error(self.name, exc) from exc
