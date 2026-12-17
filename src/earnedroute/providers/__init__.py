"""Model providers. Live providers use raw HTTP via httpx; the mock needs nothing."""

from __future__ import annotations

import os
from collections.abc import Mapping

from .anthropic import AnthropicProvider
from .base import (
    AuthError,
    CompletionRequest,
    CompletionResponse,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
)
from .gemini import GeminiProvider
from .mock import MockProvider, MockScenario
from .ollama import OllamaProvider
from .openai import OpenAIProvider

PROVIDER_CLASSES: dict[str, type[Provider]] = {
    "mock": MockProvider,
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "ollama": OllamaProvider,
}

# A live provider counts as configured when this environment variable is set.
LIVE_PROVIDER_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ollama": "OLLAMA_HOST",
}


def configured_live_providers(env: Mapping[str, str] | None = None) -> set[str]:
    env = os.environ if env is None else env
    return {name for name, var in LIVE_PROVIDER_ENV.items() if env.get(var)}


def build_provider(name: str) -> Provider:
    try:
        cls = PROVIDER_CLASSES[name]
    except KeyError as exc:
        raise ValueError(f"unknown provider '{name}'") from exc
    return cls()


__all__ = [
    "AnthropicProvider",
    "AuthError",
    "CompletionRequest",
    "CompletionResponse",
    "GeminiProvider",
    "LIVE_PROVIDER_ENV",
    "MockProvider",
    "MockScenario",
    "OllamaProvider",
    "OpenAIProvider",
    "PROVIDER_CLASSES",
    "Provider",
    "ProviderError",
    "ProviderTimeout",
    "RateLimitError",
    "build_provider",
    "configured_live_providers",
]
