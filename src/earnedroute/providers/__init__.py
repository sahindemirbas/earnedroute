"""Model providers. Live providers use raw HTTP via httpx; the mock needs nothing."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from ._oauth import login_problem
from .anthropic import AnthropicProvider
from .anthropic_oauth import AnthropicOAuthProvider
from .antigravity import AntigravityProvider
from .base import (
    AuthError,
    CompletionRequest,
    CompletionResponse,
    Message,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
    ToolCall,
    ToolSpec,
)
from .codex import OpenAICodexProvider
from .gemini import GeminiProvider
from .mock import MockProvider, MockScenario, MockTurn, final_turn, tool_turn
from .ollama import OllamaProvider, normalise_host
from .openai import OpenAICompatibleProvider, OpenAIProvider

PROVIDER_CLASSES: dict[str, type[Provider]] = {
    "mock": MockProvider,
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "ollama": OllamaProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "openai-codex": OpenAICodexProvider,
    "anthropic-oauth": AnthropicOAuthProvider,
    "antigravity": AntigravityProvider,
}

# Opt-in providers that use a subscription through the vendor's own CLI sign-in instead of an API key.
SUBSCRIPTION_PROVIDERS = frozenset({"openai-codex", "anthropic-oauth", "antigravity"})

# A live provider counts as configured when this environment variable is set.
LIVE_PROVIDER_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ollama": "OLLAMA_HOST",
}


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_base_url(base_url: str | None, env: Mapping[str, str]) -> tuple[str | None, list[str]]:
    """Fill ${NAME} references in a base_url from the environment.

    Returns (url, missing names). This keeps account details such as a cloud
    project id out of a roster file that is committed.
    """
    if not base_url:
        return base_url, []
    missing = [name for name in _ENV_REF.findall(base_url) if not env.get(name)]
    if missing:
        return base_url, missing
    return _ENV_REF.sub(lambda m: env[m.group(1)], base_url), []


def configured_live_providers(env: Mapping[str, str] | None = None) -> set[str]:
    env = os.environ if env is None else env
    return {name for name, var in LIVE_PROVIDER_ENV.items() if env.get(var)}


def build_providers(roster, *, mock: bool = False, env: Mapping[str, str] | None = None
                    ) -> tuple[dict[str, Provider], dict[str, str]]:
    """Build one provider per provider key for the enabled routes.

    Returns (providers, skipped) where skipped maps route name to the reason it
    has no provider: mock routes outside mock mode, live routes in mock mode,
    or a missing key. Key values are read from the environment, never from files.
    """
    env = os.environ if env is None else env
    providers: dict[str, Provider] = {}
    skipped: dict[str, str] = {}
    for route in roster.routes:
        if not route.enabled:
            continue
        if mock or route.provider == "mock":
            if mock and route.provider == "mock":
                providers.setdefault("mock", MockProvider())
            else:
                skipped[route.name] = ("live route, not called in mock mode" if mock
                                       else "mock route, used only with --mock")
            continue
        base_url, missing = expand_base_url(route.base_url, env)
        if missing:
            skipped[route.name] = "missing variable for base_url: set " + ", ".join(missing)
            continue
        if route.provider in SUBSCRIPTION_PROVIDERS:
            # Signed in with the official CLI or skipped with what to run; tokens stay in the CLI's files.
            problem = login_problem(route.provider, env)
            if problem:
                skipped[route.name] = problem
            elif route.provider_key not in providers:
                providers[route.provider_key] = PROVIDER_CLASSES[route.provider](base_url=base_url, env=env)
            continue
        if route.provider == "ollama":
            # Ollama needs no key: the route's base_url or OLLAMA_HOST configures it.
            host = base_url or env.get(LIVE_PROVIDER_ENV["ollama"])
            if not host:
                skipped[route.name] = f"missing host: set {LIVE_PROVIDER_ENV['ollama']} or the route's base_url"
                continue
            if route.provider_key not in providers:
                providers[route.provider_key] = OllamaProvider(base_url=normalise_host(host))
            continue
        var = route.api_key_env or LIVE_PROVIDER_ENV.get(route.provider, "")
        value = env.get(var) if var else None
        if var and not value:
            skipped[route.name] = f"missing key: set {var}"
            continue
        if route.provider_key in providers:
            continue
        cls = PROVIDER_CLASSES[route.provider]
        providers[route.provider_key] = cls(value, base_url=base_url)
    return providers, skipped


def build_provider(name: str) -> Provider:
    try:
        cls = PROVIDER_CLASSES[name]
    except KeyError as exc:
        raise ValueError(f"unknown provider '{name}'") from exc
    return cls()


__all__ = [
    "AnthropicOAuthProvider",
    "AnthropicProvider",
    "AntigravityProvider",
    "AuthError",
    "CompletionRequest",
    "CompletionResponse",
    "GeminiProvider",
    "LIVE_PROVIDER_ENV",
    "MockProvider",
    "Message",
    "MockScenario",
    "MockTurn",
    "OllamaProvider",
    "OpenAICompatibleProvider",
    "OpenAICodexProvider",
    "OpenAIProvider",
    "PROVIDER_CLASSES",
    "Provider",
    "ProviderError",
    "ProviderTimeout",
    "RateLimitError",
    "SUBSCRIPTION_PROVIDERS",
    "ToolCall",
    "ToolSpec",
    "build_provider",
    "build_providers",
    "configured_live_providers",
    "final_turn",
    "tool_turn",
]
