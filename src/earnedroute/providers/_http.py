"""Shared HTTP plumbing for the live providers (raw httpx, no vendor SDKs)."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

from .base import AuthError, Provider, ProviderError, ProviderTimeout, RateLimitError


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header given in seconds. HTTP-date values are ignored."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def raise_for_status(provider: str, response: httpx.Response) -> None:
    """Map HTTP error codes onto the provider error hierarchy."""
    code = response.status_code
    if code < 400:
        return
    detail = response.text[:200]
    message = f"{provider}: HTTP {code}: {detail}"
    if code == 429:
        raise RateLimitError(message, retry_after=parse_retry_after(response.headers.get("retry-after")))
    if code in (401, 403):
        raise AuthError(message, status_code=code)
    if code == 408 or code >= 500:
        raise ProviderError(message, status_code=code, retryable=True)
    raise ProviderError(message, status_code=code, retryable=False)


class HTTPProvider(Provider):
    """Base class for providers that POST JSON to a vendor endpoint."""

    default_base_url = ""
    api_key_env: str | None = None

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        client: httpx.Client | None = None,
        timeout: float = 60.0,
    ) -> None:
        if api_key is None and self.api_key_env:
            api_key = os.environ.get(self.api_key_env)
        self.api_key = api_key
        self.base_url = (base_url or self.default_base_url).rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)

    def _require_key(self) -> str:
        if not self.api_key:
            raise AuthError(f"{self.name}: missing API key, set {self.api_key_env}")
        return self.api_key

    def _post(
        self, url: str, *, payload: dict[str, Any], headers: dict[str, str], timeout: float | None = None
    ) -> tuple[Any, float]:
        start = time.perf_counter()
        try:
            kwargs: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
            response = self._client.post(url, json=payload, headers=headers, **kwargs)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"{self.name}: request timed out") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"{self.name}: transport error: {exc}", retryable=True) from exc
        latency_ms = (time.perf_counter() - start) * 1000.0
        raise_for_status(self.name, response)
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError(f"{self.name}: response body is not JSON") from exc
        return data, latency_ms


def shape_error(provider: str, exc: Exception) -> ProviderError:
    return ProviderError(f"{provider}: unexpected response shape ({exc.__class__.__name__}: {exc})")
