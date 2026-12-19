"""Sign-in state of the official vendor CLIs (Codex, Claude Code, Antigravity `agy`).

The subscription providers read the CLIs' own credential files at call time and
never copy, log or refresh them: when a token has expired the call fails with a
message that says which CLI to run. Writing a rotated refresh token back would
race the CLI, which keeps refreshing on its own schedule, so earnedroute leaves
that to the CLI. The `agy` token is never opened at all; only its location is
checked and linked into a private HOME for the `agy` process.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .base import AuthError

CODEX_HINT = "run `codex login` (ChatGPT sign-in), or run `codex` once to refresh the token"
CLAUDE_HINT = (
    "run `claude` and sign in with /login, or run `claude` once to refresh the token "
    "(or set CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`)"
)
AGY_HINT = "run `agy login` once (Google sign-in)"
AGY_TOKEN_FILES = ("jetski-standalone-oauth-token", "antigravity-oauth-token")
EXPIRY_MARGIN_S = 60.0


def scrub(text: str, *secrets: str | None) -> str:
    """Replace every secret value in text; used on every error that could echo a request."""
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    return text


def _home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or Path.home())


def codex_auth_path(env: Mapping[str, str]) -> Path:
    base = env.get("CODEX_HOME")
    return Path(base) / "auth.json" if base else _home(env) / ".codex" / "auth.json"


def claude_credentials_path(env: Mapping[str, str]) -> Path:
    base = env.get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".credentials.json" if base else _home(env) / ".claude" / ".credentials.json"


def _load(path: Path, provider: str, hint: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise AuthError(f"{provider}: not signed in ({path} not found); {hint}") from None
    except (OSError, ValueError) as exc:
        raise AuthError(f"{provider}: cannot read {path} ({exc.__class__.__name__}); {hint}") from None
    if not isinstance(data, dict):
        raise AuthError(f"{provider}: {path} is not a credentials object; {hint}")
    return data


def jwt_claims(token: str) -> dict:
    """Claims of a JWT without verifying it (only used for expiry and account id)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


@dataclass(frozen=True)
class CodexLogin:
    access_token: str
    account_id: str


def read_codex_login(env: Mapping[str, str], now: float | None = None) -> CodexLogin:
    """The ChatGPT access token the Codex CLI stored, or AuthError with what to run."""
    now = time.time() if now is None else now
    path = codex_auth_path(env)
    tokens = _load(path, "openai-codex", CODEX_HINT).get("tokens") or {}
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token:
        raise AuthError(f"openai-codex: no ChatGPT sign-in in {path} (API-key login does not count); {CODEX_HINT}")
    claims = jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and exp <= now + EXPIRY_MARGIN_S:
        raise AuthError(f"openai-codex: the ChatGPT access token has expired; {CODEX_HINT}")
    account = tokens.get("account_id") or (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
    return CodexLogin(token, str(account or ""))


def read_claude_token(env: Mapping[str, str], now: float | None = None) -> str:
    """The Claude Code OAuth access token, or AuthError with what to run."""
    if env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return env["CLAUDE_CODE_OAUTH_TOKEN"]
    now = time.time() if now is None else now
    path = claude_credentials_path(env)
    oauth = _load(path, "anthropic-oauth", CLAUDE_HINT).get("claudeAiOauth") or {}
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    if not isinstance(token, str) or not token:
        raise AuthError(f"anthropic-oauth: Claude Code is not signed in ({path} has no token); {CLAUDE_HINT}")
    expires = oauth.get("expiresAt")
    if isinstance(expires, (int, float)) and expires > 0 and expires / 1000.0 <= now + EXPIRY_MARGIN_S:
        raise AuthError(f"anthropic-oauth: the Claude Code access token has expired; {CLAUDE_HINT}")
    return token


def agy_binary(env: Mapping[str, str]) -> str | None:
    explicit = env.get("AGY_BIN")
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else None
    found = shutil.which("agy", path=env.get("PATH"))
    if found:
        return found
    local = _home(env) / ".local" / "bin" / "agy"
    return str(local) if os.access(local, os.X_OK) else None


def agy_token_path(env: Mapping[str, str]) -> Path | None:
    """Where agy keeps its sign-in. Only the path is used, the file is never opened."""
    base = (
        Path(env["ANTIGRAVITY_CONFIG_DIR"])
        if env.get("ANTIGRAVITY_CONFIG_DIR")
        else (_home(env) / ".gemini" / "antigravity-cli")
    )
    for name in AGY_TOKEN_FILES:
        if (base / name).is_file():
            return base / name
    return None


def login_problem(provider: str, env: Mapping[str, str]) -> str | None:
    """Why a subscription provider cannot be used here, or None when its CLI is signed in."""
    try:
        if provider == "openai-codex":
            read_codex_login(env)
        elif provider == "anthropic-oauth":
            read_claude_token(env)
        elif provider == "antigravity":
            if agy_binary(env) is None:
                return "antigravity: the `agy` CLI is not installed or not on PATH (or set AGY_BIN)"
            if agy_token_path(env) is None:
                return f"antigravity: agy is not signed in; {AGY_HINT}"
    except AuthError as exc:
        return str(exc)
    return None
