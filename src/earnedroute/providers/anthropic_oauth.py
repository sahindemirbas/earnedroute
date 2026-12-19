"""Claude models through a Claude subscription, with the Claude Code CLI's OAuth login."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

import httpx

from ._oauth import read_claude_token, scrub
from .anthropic import AnthropicProvider
from .base import AuthError, CompletionRequest, CompletionResponse, ProviderError

CLAUDE_CODE_SYSTEM = "You are Claude Code, Anthropic's official CLI for Claude."
OAUTH_BETAS = "claude-code-20250219,oauth-2025-04-20"
CLAUDE_CODE_VERSION = "2.1.302"


class AnthropicOAuthProvider(AnthropicProvider):
    """The Messages API with a Bearer token from ~/.claude/.credentials.json.

    Subscription OAuth requests must identify as Claude Code: the beta flags,
    the claude-cli user agent and a system prompt that starts with the Claude
    Code sentence. The caller's system prompt follows as a second block.
    """

    name = "anthropic-oauth"
    api_key_env = None

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(None, base_url=base_url, client=client, timeout=timeout)
        self.env = os.environ if env is None else env

    def build_payload(self, request: CompletionRequest) -> dict[str, Any]:
        body = super().build_payload(request)
        blocks = [{"type": "text", "text": CLAUDE_CODE_SYSTEM}]
        if request.system:
            blocks.append({"type": "text", "text": request.system})
        body["system"] = blocks
        return body

    def headers(self, token: str) -> dict[str, str]:
        return {
            "authorization": f"Bearer {token}",
            "anthropic-version": self.api_version,
            "anthropic-beta": OAUTH_BETAS,
            "user-agent": f"claude-cli/{CLAUDE_CODE_VERSION} (external, cli)",
            "x-app": "cli",
            "content-type": "application/json",
        }

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        token = read_claude_token(self.env)
        try:
            data, latency = self._post(
                f"{self.base_url}/v1/messages",
                payload=self.build_payload(request),
                headers=self.headers(token),
                timeout=request.timeout_s,
            )
        except ProviderError as exc:
            exc.args = (scrub(str(exc), token),)
            if isinstance(exc, AuthError):
                exc.args = (exc.args[0] + " (run `claude` once to refresh the login)",)
            raise
        return self.parse_response(data, request, latency)
