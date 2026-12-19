"""Gemini models through a Google AI subscription, by driving Google's official `agy` CLI.

No HTTP and no token handling: each call runs `agy` once in stream-json mode,
in a private temporary HOME that only links agy's own sign-in file, with the
whole conversation inline on stdin (no GEMINI.md workspace rules: long rule
files trigger HTTP 429 from the backend).

Agent mode: tools are offered as a text protocol (<tool_call>{json}</tool_call>)
and parsed back into ToolCalls, so earnedroute's own tool loop and sandbox run
them. agy's native tools (run_command, write_to_file, ...) are never allowed to
run: the first native tool step kills the process and fails the call.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from ._oauth import AGY_HINT, agy_binary, agy_token_path
from .base import (
    STOP_END,
    STOP_TOOL_USE,
    AuthError,
    CompletionRequest,
    CompletionResponse,
    Provider,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
    ToolCall,
)

PREAMBLE = (
    "You are used as a plain model backend. Do not use any of your own tools (no shell commands, no file "
    "reads or writes, no browsing). Answer from the text below only."
)
TOOL_PROTOCOL = (
    "Tools you may call are listed below as JSON schemas. To call one, output only blocks of the form\n"
    '<tool_call>{"name": "TOOL_NAME", "arguments": {...}}</tool_call>\n'
    "and stop; the results come back in the next turn. Never invent tool results. "
    "When no tool is needed, answer normally."
)
_TOOL_BLOCK = re.compile(r"<tool_call>(.*?)</tool_call>", re.S)

Runner = Callable[[list[str], str, str, dict[str, str], float], Iterator[str]]


def render_prompt(request: CompletionRequest) -> str:
    sections = [PREAMBLE]
    if request.tools:
        schemas = [{"name": t.name, "description": t.description, "parameters": t.parameters} for t in request.tools]
        sections.append(TOOL_PROTOCOL + "\n" + json.dumps(schemas, ensure_ascii=False))
    if request.system:
        sections.append("## Instructions\n" + request.system)
    turns = []
    for m in request.conversation():
        if m.role == "tool":
            label = "error" if m.is_error else "result"
            turns.append(f"### Tool {label} ({m.name or 'tool'}, id {m.tool_call_id}):\n{m.content}")
        elif m.role == "assistant":
            calls = "".join(
                f"\n<tool_call>{json.dumps({'name': c.name, 'arguments': c.arguments})}</tool_call>"
                for c in m.tool_calls
            )
            turns.append(f"### Assistant:\n{m.content}{calls}")
        else:
            turns.append(f"### User:\n{m.content}")
    sections.append("## Conversation\n" + "\n\n".join(turns))
    return "\n\n".join(sections)


def parse_tool_calls(text: str) -> tuple[str, list[ToolCall]]:
    calls: list[ToolCall] = []
    for index, block in enumerate(_TOOL_BLOCK.findall(text)):
        try:
            value = json.loads(block.strip())
        except ValueError as exc:
            calls.append(
                ToolCall(
                    id=f"agy_call_{index}",
                    name="unknown",
                    error=f"tool call was not valid JSON ({exc}); send a JSON object",
                )
            )
            continue
        if not isinstance(value, dict):
            continue
        func = value.get("function") if isinstance(value.get("function"), dict) else value
        args = func.get("arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except ValueError:
                args = None
        calls.append(
            ToolCall(
                id=str(value.get("id") or f"agy_call_{index}"),
                name=str(func.get("name")),
                arguments=args if isinstance(args, dict) else {},
                error=None if isinstance(args, dict) else "tool arguments must be a JSON object",
            )
        )
    return _TOOL_BLOCK.sub("", text).strip(), calls


def run_agy(cmd: list[str], prompt: str, cwd: str, env: dict[str, str], timeout: float) -> Iterator[str]:
    """Run agy and yield its stdout lines; the process is killed when the caller stops reading."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
    )
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt + "\n")
        proc.stdin.close()
        yield from proc.stdout
        proc.wait()
        if not timer.is_alive() and proc.returncode not in (0, None):
            raise ProviderTimeout(f"antigravity: agy did not finish in {timeout:.0f} s")
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()


class AntigravityProvider(Provider):
    name = "antigravity"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str | None = None,
        env: Mapping[str, str] | None = None,
        runner: Runner | None = None,
        timeout: float = 180.0,
    ) -> None:
        self.env = os.environ if env is None else env
        self.runner = runner or run_agy
        self.timeout = timeout

    def command(self, request: CompletionRequest, binary: str) -> list[str]:
        cmd = [binary, "--output-format", "stream-json", "--disable-slash-commands", "--model", request.model]
        if request.effort:
            cmd += ["--effort", request.effort]
        return cmd

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        binary, token_path = agy_binary(self.env), agy_token_path(self.env)
        if binary is None:
            raise AuthError("antigravity: the `agy` CLI is not installed or not on PATH (or set AGY_BIN)")
        if token_path is None:
            raise AuthError(f"antigravity: agy is not signed in; {AGY_HINT}")
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="earnedroute_agy_") as tmp:
            home = Path(tmp) / "home"
            config = home / ".gemini" / "antigravity-cli"
            config.mkdir(parents=True)
            (config / token_path.name).symlink_to(token_path)  # linked, never read
            env = {**self.env, "HOME": str(home), "USERPROFILE": str(home)}
            env.pop("ANTIGRAVITY_CONFIG_DIR", None)
            work = Path(tmp) / "work"
            work.mkdir()
            lines = self.runner(
                self.command(request, binary), render_prompt(request), str(work), env, request.timeout_s or self.timeout
            )
            result = self.read_events(lines)
        result["latency_ms"] = (time.perf_counter() - start) * 1000.0
        return self.to_response(result, request)

    def read_events(self, lines: Iterator[str]) -> dict[str, Any]:
        text: list[str] = []
        result: dict[str, Any] | None = None
        try:
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("event")
                if kind == "step_update":
                    step = event.get("step_update") or {}
                    if step.get("step_type") == "tool":
                        raise ProviderError(
                            f"antigravity: agy tried to run its own tool "
                            f"'{step.get('tool_name', '?')}'; earnedroute stopped it"
                        )
                    if step.get("text_delta"):
                        text.append(step["text_delta"])
                elif kind == "result":
                    result = event.get("result") or {}
                    break
        finally:
            close = getattr(lines, "close", None)
            if close is not None:
                close()
        if result is None:
            raise ProviderError("antigravity: agy ended without a result", retryable=True)
        if result.get("status") != "SUCCESS" or result.get("error"):
            self._raise(str(result.get("error") or f"status {result.get('status')}"))
        return {"text": "".join(text) or str(result.get("response") or ""), "usage": result.get("usage") or {}}

    def _raise(self, error: str) -> None:
        message = f"antigravity: {error.splitlines()[0][:300] if error else 'unknown error'}"
        low = error.lower()
        if "429" in low or "resource_exhausted" in low or "quota" in low:
            raise RateLimitError(message)
        if "not authenticated" in low or "sign in" in low or "login" in low:
            raise AuthError(message + f"; {AGY_HINT}")
        if "not recognized" in low or "invalid model" in low:
            raise ProviderError(message, status_code=404)
        raise ProviderError(message, retryable=False)

    def to_response(self, result: dict[str, Any], request: CompletionRequest) -> CompletionResponse:
        text, calls = parse_tool_calls(result["text"]) if request.tools else (result["text"].strip(), [])
        usage = result["usage"]
        return CompletionResponse(
            text=text,
            model=request.model,
            input_tokens=int(usage.get("input_tokens", 0) or 0),
            output_tokens=int(usage.get("output_tokens", 0) or 0),
            latency_ms=result.get("latency_ms", 0.0),
            tool_calls=tuple(calls),
            stop_reason=STOP_TOOL_USE if calls else STOP_END,
            raw=result,
        )
