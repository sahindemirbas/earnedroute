"""Subscription providers: Codex (ChatGPT), Claude Code OAuth and Antigravity (agy). No credentials needed."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import httpx
import pytest

from earnedroute.providers import (
    AnthropicOAuthProvider,
    AntigravityProvider,
    AuthError,
    CompletionRequest,
    Message,
    OpenAICodexProvider,
    ProviderError,
    ToolCall,
    ToolSpec,
    build_providers,
)
from earnedroute.providers.anthropic_oauth import CLAUDE_CODE_SYSTEM
from earnedroute.providers.antigravity import parse_tool_calls, render_prompt
from earnedroute.roster import TASK_TYPES, check_roster, load_roster
from earnedroute.scaffold import build_roster
from earnedroute.selection import RouteSelector

ROOT = Path(__file__).resolve().parents[1]
SUB_ROSTER = ROOT / "evals" / "roster_subscription.yaml"
SECRET = "sk-test-SECRET-token-value-1234567890"


def fake_jwt(exp: float, secret: str = SECRET) -> str:
    claims = {"exp": int(exp), "https://api.openai.com/auth": {"chatgpt_account_id": "acct-1"}, "s": secret}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"h.{body}.sig"


def codex_home(tmp_path: Path, exp: float | None = None) -> dict[str, str]:
    token = fake_jwt(exp if exp is not None else time.time() + 3600)
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "auth.json").write_text(
        json.dumps(
            {"auth_mode": "chatgpt", "tokens": {"access_token": token, "refresh_token": "r", "account_id": "acct-1"}}
        )
    )
    return {"HOME": str(tmp_path), "PATH": ""}


def claude_home(tmp_path: Path, expires_ms: int | None = None) -> dict[str, str]:
    (tmp_path / ".claude").mkdir()
    exp = expires_ms if expires_ms is not None else int((time.time() + 3600) * 1000)
    (tmp_path / ".claude" / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": SECRET, "refreshToken": "r", "expiresAt": exp}})
    )
    return {"HOME": str(tmp_path), "PATH": ""}


def sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


COMPLETED_TEXT = {
    "type": "response.completed",
    "response": {
        "model": "gpt-6.1-sol",
        "status": "completed",
        "usage": {"input_tokens": 11, "output_tokens": 2},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
    },
}

# --- openai-codex ---------------------------------------------------------------------------


def test_codex_request_shape_and_headers(tmp_path):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["headers"], seen["body"] = str(request.url), request.headers, json.loads(request.content)
        return httpx.Response(200, content=sse(COMPLETED_TEXT))

    p = OpenAICodexProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=codex_home(tmp_path))
    resp = p.complete(CompletionRequest(model="gpt-6.1-sol", prompt="hi", system="be brief", effort="low"))
    assert resp.text == "OK" and (resp.input_tokens, resp.output_tokens) == (11, 2)
    assert seen["url"] == "https://chatgpt.com/backend-api/codex/responses"
    body = seen["body"]
    assert body["store"] is False and body["stream"] is True and body["instructions"] == "be brief"
    assert body["input"] == [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}]
    assert body["reasoning"] == {"effort": "low"} and "max_output_tokens" not in body
    assert seen["headers"]["authorization"].startswith("Bearer h.")
    assert seen["headers"]["chatgpt-account-id"] == "acct-1"
    assert seen["headers"]["originator"] == "earnedroute"


def test_codex_tool_call_round_trip(tmp_path):
    bodies = []
    call = {"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": '{"path": "a.py"}'}

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=sse(
                {"type": "response.output_item.done", "item": call},
                {"type": "response.completed", "response": {"output": []}},
            ),
        )

    p = OpenAICodexProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=codex_home(tmp_path))
    tools = (ToolSpec("read_file", "read", {"type": "object", "properties": {"path": {"type": "string"}}}),)
    resp = p.complete(CompletionRequest(model="m", prompt="go", tools=tools))
    assert resp.stop_reason == "tool_use" and resp.tool_calls[0] == ToolCall("c1", "read_file", {"path": "a.py"})
    assert bodies[0]["tools"][0]["name"] == "read_file" and bodies[0]["tool_choice"] == "auto"
    convo = (
        Message("user", "go"),
        Message("assistant", "", tool_calls=resp.tool_calls),
        Message("tool", "print(1)", tool_call_id="c1", name="read_file"),
    )
    p.complete(CompletionRequest(model="m", prompt="", messages=convo, tools=tools))
    assert bodies[1]["input"][1] == {
        "type": "function_call",
        "call_id": "c1",
        "name": "read_file",
        "arguments": '{"path": "a.py"}',
    }
    assert bodies[1]["input"][2] == {"type": "function_call_output", "call_id": "c1", "output": "print(1)"}


def test_codex_missing_and_expired_login(tmp_path):
    with pytest.raises(AuthError, match="codex login"):
        OpenAICodexProvider(env={"HOME": str(tmp_path)}).complete(CompletionRequest(model="m", prompt="x"))
    env = codex_home(tmp_path, exp=time.time() - 10)
    with pytest.raises(AuthError, match="expired") as info:
        OpenAICodexProvider(env=env).complete(CompletionRequest(model="m", prompt="x"))
    assert SECRET not in str(info.value)


def test_codex_errors_never_contain_the_token(tmp_path):
    env = codex_home(tmp_path)
    token = json.loads((tmp_path / ".codex" / "auth.json").read_text())["tokens"]["access_token"]

    def handler(request):
        return httpx.Response(403, text=f"plan does not include Codex; got {request.headers['authorization']}")

    p = OpenAICodexProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=env)
    with pytest.raises(AuthError) as info:
        p.complete(CompletionRequest(model="m", prompt="x"))
    assert token not in str(info.value) and "[redacted]" in str(info.value) and "Codex" in str(info.value)

    def failed(request):
        return httpx.Response(
            200,
            content=sse({"type": "response.failed", "response": {"error": {"message": f"bad model, token {token}"}}}),
        )

    p = OpenAICodexProvider(client=httpx.Client(transport=httpx.MockTransport(failed)), env=env)
    with pytest.raises(ProviderError) as info:
        p.complete(CompletionRequest(model="m", prompt="x"))
    assert token not in str(info.value)


# --- anthropic-oauth ------------------------------------------------------------------------


def test_claude_oauth_request_shape_and_headers(tmp_path):
    seen = {}

    def handler(request):
        seen["headers"], seen["body"] = request.headers, json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": "OK"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )

    p = AnthropicOAuthProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=claude_home(tmp_path))
    assert p.complete(CompletionRequest(model="claude-opus-5-5", prompt="hi", system="rules")).text == "OK"
    h = seen["headers"]
    assert h["authorization"] == f"Bearer {SECRET}" and "x-api-key" not in h
    assert h["anthropic-beta"] == "claude-code-20250219,oauth-2025-04-20" and h["x-app"] == "cli"
    assert h["user-agent"].startswith("claude-cli/")
    assert (
        seen["body"]["system"][0]["text"]
        == CLAUDE_CODE_SYSTEM
        == ("You are Claude Code, Anthropic's official CLI for Claude.")
    )
    assert seen["body"]["system"][1]["text"] == "rules"


def test_claude_oauth_tool_round_trip(tmp_path):
    def handler(request):
        body = json.loads(request.content)
        if len(body["messages"]) == 1:
            return httpx.Response(
                200,
                json={
                    "stop_reason": "tool_use",
                    "usage": {},
                    "content": [{"type": "tool_use", "id": "t1", "name": "run_tests", "input": {}}],
                },
            )
        assert body["messages"][2]["content"][0]["type"] == "tool_result"
        return httpx.Response(
            200, json={"stop_reason": "end_turn", "usage": {}, "content": [{"type": "text", "text": "done"}]}
        )

    p = AnthropicOAuthProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=claude_home(tmp_path))
    tools = (ToolSpec("run_tests", "run"),)
    first = p.complete(CompletionRequest(model="m", prompt="go", tools=tools))
    assert first.stop_reason == "tool_use"
    convo = (
        Message("user", "go"),
        Message("assistant", "", tool_calls=first.tool_calls),
        Message("tool", "1 passed", tool_call_id="t1", name="run_tests"),
    )
    assert p.complete(CompletionRequest(model="m", prompt="", messages=convo, tools=tools)).text == "done"


def test_claude_oauth_missing_expired_and_scrubbed(tmp_path):
    with pytest.raises(AuthError, match="claude"):
        AnthropicOAuthProvider(env={"HOME": str(tmp_path)}).complete(CompletionRequest(model="m", prompt="x"))
    env = claude_home(tmp_path, expires_ms=int((time.time() - 100) * 1000))
    with pytest.raises(AuthError, match="expired"):
        AnthropicOAuthProvider(env=env).complete(CompletionRequest(model="m", prompt="x"))
    (tmp_path / "b").mkdir()
    env = claude_home(tmp_path / "b")

    def handler(request):
        return httpx.Response(401, text=f"invalid bearer {SECRET}")

    p = AnthropicOAuthProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=env)
    with pytest.raises(AuthError) as info:
        p.complete(CompletionRequest(model="m", prompt="x"))
    assert SECRET not in str(info.value) and "claude" in str(info.value)


def test_claude_oauth_env_token(tmp_path):
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={"content": [], "usage": {}})

    env = {"HOME": str(tmp_path), "CLAUDE_CODE_OAUTH_TOKEN": "setup-token-abcdefgh"}
    AnthropicOAuthProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=env).complete(
        CompletionRequest(model="m", prompt="x")
    )
    assert seen["auth"] == "Bearer setup-token-abcdefgh"


# --- antigravity ----------------------------------------------------------------------------


def agy_env(tmp_path: Path) -> dict[str, str]:
    binary = tmp_path / "bin" / "agy"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    cfg = tmp_path / ".gemini" / "antigravity-cli"
    cfg.mkdir(parents=True)
    (cfg / "antigravity-oauth-token").write_text(SECRET)
    return {"HOME": str(tmp_path), "PATH": str(binary.parent)}


def events(*items: dict) -> list[str]:
    return [json.dumps(i) + "\n" for i in items]


def result(text: str, status: str = "SUCCESS", error: str | None = None) -> list[str]:
    res = {"status": status, "response": text, "usage": {"input_tokens": 7, "output_tokens": 3}}
    if error:
        res["error"] = error
    return events(
        {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": text}},
        {"event": "result", "result": res},
    )


def test_antigravity_runs_agy_in_private_home(tmp_path):
    seen = {}

    def runner(cmd, prompt, cwd, env, timeout):
        home = Path(env["HOME"])
        link = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        seen.update(cmd=cmd, prompt=prompt, home=home, link=link.is_symlink(), cwd=cwd)
        return iter(result("OK"))

    env = agy_env(tmp_path)
    resp = AntigravityProvider(env=env, runner=runner).complete(
        CompletionRequest(model="gemini-4-hydrogen", prompt="Say OK", system="short")
    )
    assert resp.text == "OK" and (resp.input_tokens, resp.output_tokens) == (7, 3)
    assert seen["cmd"][1:] == [
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--model",
        "gemini-4-hydrogen",
    ]
    assert seen["home"] != tmp_path and seen["link"] and seen["cwd"] != str(tmp_path)
    assert "Say OK" in seen["prompt"] and "short" in seen["prompt"] and SECRET not in seen["prompt"]
    assert not seen["home"].exists()  # the private HOME is removed after the call


def test_antigravity_tool_protocol_round_trip(tmp_path):
    prompts = []
    reply = 'Let me look.<tool_call>{"name": "read_file", "arguments": {"path": "a.py"}}</tool_call>'

    def runner(cmd, prompt, cwd, env, timeout):
        prompts.append(prompt)
        return iter(result(reply if len(prompts) == 1 else "fixed"))

    p = AntigravityProvider(env=agy_env(tmp_path), runner=runner)
    tools = (ToolSpec("read_file", "read a file"),)
    first = p.complete(CompletionRequest(model="m", prompt="fix it", tools=tools))
    assert first.stop_reason == "tool_use" and first.tool_calls[0].name == "read_file"
    assert first.tool_calls[0].arguments == {"path": "a.py"} and first.text == "Let me look."
    assert "<tool_call>" in prompts[0] and '"read_file"' in prompts[0]
    convo = (
        Message("user", "fix it"),
        Message("assistant", first.text, tool_calls=first.tool_calls),
        Message("tool", "x = 1", tool_call_id=first.tool_calls[0].id, name="read_file"),
    )
    assert p.complete(CompletionRequest(model="m", prompt="", messages=convo, tools=tools)).text == "fixed"
    assert "x = 1" in prompts[1] and "Tool result (read_file" in prompts[1]


def test_antigravity_native_tool_is_stopped(tmp_path):
    closed = []

    def runner(cmd, prompt, cwd, env, timeout):
        def gen():
            try:
                yield from events(
                    {"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "run_command"}}
                )
                yield from result("never")
            finally:
                closed.append(True)

        return gen()

    with pytest.raises(ProviderError, match="run_command"):
        AntigravityProvider(env=agy_env(tmp_path), runner=runner).complete(CompletionRequest(model="m", prompt="x"))
    assert closed == [True]


def test_antigravity_missing_login_and_errors(tmp_path):
    with pytest.raises(AuthError, match="agy"):
        AntigravityProvider(env={"HOME": str(tmp_path), "PATH": ""}).complete(CompletionRequest(model="m", prompt="x"))
    env = agy_env(tmp_path)
    for error, kind in (
        ("HTTP 429 RESOURCE_EXHAUSTED", "RateLimitError"),
        ("model gemini-x is not recognized as a known model", "ProviderError"),
    ):

        def runner(cmd, prompt, cwd, env, timeout, error=error):
            return iter(result("", status="ERROR", error=error))

        with pytest.raises(ProviderError) as info:
            AntigravityProvider(env=env, runner=runner).complete(CompletionRequest(model="m", prompt="x"))
        assert type(info.value).__name__ == kind and SECRET not in str(info.value)


def test_render_and_parse_helpers():
    text, calls = parse_tool_calls(
        '<tool_call>{"id": "a", "type": "function", "function": {"name": "t", "arguments": "{\\"k\\": 1}"}}</tool_call>'
    )
    assert text == "" and calls[0] == ToolCall("a", "t", {"k": 1})
    _, bad = parse_tool_calls("<tool_call>{nope</tool_call>")
    assert bad[0].error
    assert "Conversation" in render_prompt(CompletionRequest(model="m", prompt="p"))


# --- roster, availability and fallback ------------------------------------------------------


def test_subscription_roster_checks_clean_and_matches_packaged_copy():
    roster = load_roster(SUB_ROSTER)
    assert len(roster.routes) == 11 and roster.orchestrator == "claude-opus-5-5"
    assert [r.name for r in roster.routes if not r.enabled] == ["gemini-4-argon"]
    assert {r.provider for r in roster.routes} == {"openai-codex", "anthropic-oauth", "antigravity"}
    assert all(r.billing == "subscription" and r.list_price == 0 for r in roster.routes)
    assert check_roster(roster) == []
    packaged = ROOT / "src" / "earnedroute" / "defaults" / "roster_subscription.yaml"
    assert packaged.read_text() == SUB_ROSTER.read_text()


def test_missing_logins_are_skipped_with_reasons(tmp_path):
    roster = load_roster(SUB_ROSTER)
    providers, skipped = build_providers(roster, env={"HOME": str(tmp_path), "PATH": ""})
    assert providers == {} and len(skipped) == 10  # every enabled route; argon is disabled
    assert "codex login" in skipped["gpt-6.1-sol"] and "claude" in skipped["claude-opus-5-5"]
    assert "agy" in skipped["gemini-4-hydrogen"]


def test_codex_missing_leaves_other_families_working(tmp_path):
    roster = load_roster(SUB_ROSTER)
    env = {**agy_env(tmp_path), **{k: v for k, v in claude_home(tmp_path).items() if k != "PATH"}}
    providers, skipped = build_providers(roster, env=env)
    assert set(providers) == {"anthropic-oauth", "antigravity"}
    assert set(skipped) == {"gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6.3-astra"}
    sel = RouteSelector(roster, available_providers=providers)
    for task_type in TASK_TYPES:
        route, origin = sel.choose(task_type)
        assert route.provider != "openai-codex" and origin == "roster_default", task_type
    claude_chain = sel.reviewers(roster.get("claude-opus-5-5"))
    assert claude_chain[0].name == "gemini-4-carbon"
    assert all(r.name != "gemini-4-argon" for r in claude_chain)  # disabled: agy does not serve it
    for gemini in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon"):
        chain = sel.reviewers(roster.get(gemini))
        assert chain and chain[0].family == "claude", gemini


def test_gpt_sol_is_default_reviewer_when_available():
    roster = load_roster(SUB_ROSTER)
    sel = RouteSelector(roster, available_providers={"openai-codex", "anthropic-oauth", "antigravity"})
    assert sel.reviewers(roster.get("claude-opus-5-5"))[0].name == "gpt-6.1-sol"
    assert sel.reviewers(roster.get("gemini-4-neon"))[0].name == "gpt-6.1-sol"
    assert all(r.family != "gpt" for r in sel.reviewers(roster.get("gpt-6.3-astra")))


def test_gpt_model_not_found_falls_over_to_the_next_reviewer(tmp_path):
    """A ChatGPT plan without the model (HTTP 400 model_not_found) fails over instead of crashing."""
    from earnedroute.resilience import ResilientCaller

    roster = load_roster(SUB_ROSTER)
    env = {**agy_env(tmp_path), **{k: v for k, v in codex_home(tmp_path).items() if k != "PATH"}}

    def handler(request):
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "model_not_found",
                    "message": "The 'gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account.",
                }
            },
        )

    providers = {
        "openai-codex": OpenAICodexProvider(client=httpx.Client(transport=httpx.MockTransport(handler)), env=env),
        "antigravity": AntigravityProvider(env=env, runner=lambda *a: iter(result("LGTM"))),
    }
    chain = RouteSelector(roster, available_providers=providers).reviewers(roster.get("claude-opus-5-5"))
    assert [r.name for r in chain[:2]] == ["gpt-6.1-sol", "gemini-4-carbon"]
    outcome = ResilientCaller(providers, sleep=lambda s: None).call(
        chain, lambda r: CompletionRequest(model=r.model_id, prompt="review this")
    )
    assert outcome.route.name == "gemini-4-carbon" and outcome.response.text == "LGTM"
    assert outcome.attempts[0].outcome == "error" and "model_not_found" in (outcome.attempts[0].error or "")


def test_init_subscription_adds_only_signed_in_providers(tmp_path):
    env = agy_env(tmp_path)
    notes: list[str] = []
    data, live = build_roster(env, subscription=True, notes=notes)
    assert live == ["gemini-4-hydrogen", "gemini-4-neon", "gemini-4-argon", "gemini-4-carbon"]
    assert any("openai-codex" in n for n in notes) and any("anthropic-oauth" in n for n in notes)
    assert all("escalate_to" not in r or r["escalate_to"] in live for r in data["routes"] if r in data["routes"][-4:])
