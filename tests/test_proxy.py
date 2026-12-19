"""The local OpenAI-compatible proxy: a real server on an ephemeral localhost port, scripted providers."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from collections import defaultdict

import pytest

from earnedroute.approval import Policy
from earnedroute.cli import main
from earnedroute.ledger import Ledger
from earnedroute.memory import Memory
from earnedroute.providers.base import (
    STOP_MAX_TOKENS,
    STOP_TOOL_USE,
    AuthError,
    CompletionResponse,
    Provider,
    ProviderError,
    ToolCall,
)
from earnedroute.proxy import Proxy, ServeConfig, ServeConfigError, heuristic_failure, make_server

from .conftest import make_roster, route

FAKE_KEY = "sk-test-not-a-real-key-0123456789"
SECRET_PROMPT = "my private prompt text 7f3a"


class Scripted(Provider):
    """Per-model queue of replies (CompletionResponse fields as dicts) or exceptions; default: an echo."""

    name = "scripted"

    def __init__(self) -> None:
        self.script: dict[str, list] = defaultdict(list)
        self.calls = []

    def complete(self, request):
        self.calls.append(request)
        queue = self.script[request.model]
        item = queue.pop(0) if queue else {}
        if isinstance(item, Exception):
            raise item
        fields = {
            "text": f"reply from {request.model}",
            "model": request.model,
            "input_tokens": 10,
            "output_tokens": 20,
        } | item
        return CompletionResponse(**fields)


def roster():
    return make_roster(
        route("small", "fam-a", 1, 1.0, 2.0, ["reasoning", "coding"], escalate_to="large"),
        route("large", "fam-b", 2, 5.0, 10.0, ["reasoning", "coding", "review"]),
        route("other", "fam-c", 1, 1.0, 2.0, ["extraction"]),
    )


class Server:
    def __init__(self, tmp_path, *, budget=1.0, config=None, token=None, env=None):
        self.provider = Scripted()
        self.db = tmp_path / "serve.db"
        self.proxy = Proxy(
            roster(),
            {"mock": self.provider},
            policy=Policy(),
            config=config or ServeConfig(),
            db_path=self.db,
            budget_usd=budget,
            mode="mock",
            sleep=lambda s: None,
            env=env if env is not None else {},
        )
        self.httpd = make_server(self.proxy, "127.0.0.1", 0, token=token, quiet=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    def request(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        conn.request(method, path, body=data, headers={"content-type": "application/json", **(headers or {})})
        resp = conn.getresponse()
        text = resp.read().decode()
        conn.close()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, text

    def chat(self, model="earnedroute/auto", content="Hello", **extra):
        body = {"model": model, "messages": [{"role": "user", "content": content}], **extra}
        status, headers, text = self.request("POST", "/v1/chat/completions", body)
        return status, headers, (json.loads(text) if not extra.get("stream") or status != 200 else text)

    def audit(self):
        with Memory(self.db) as memory:
            return memory.get_audit(self.proxy.run_id)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def make(tmp_path):
    servers = []

    def factory(**kwargs):
        server = Server(tmp_path, **kwargs)
        servers.append(server)
        return server

    yield factory
    for server in servers:
        server.close()


def test_plain_completion(make):
    srv = make()
    status, headers, body = srv.chat()
    assert status == 200
    assert headers["x-earnedroute-route"] == "small"
    assert headers["x-earnedroute-reason"] == "roster_default for reasoning"
    assert headers["x-earnedroute-escalated"] == "false"
    assert headers["x-earnedroute-cost-usd"] == "0.000050"  # 10 in at 1.0, 20 out at 2.0 per Mtok
    assert body["object"] == "chat.completion" and body["model"] == "small"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "reply from small", "refusal": None}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}


def test_system_max_tokens_and_temperature_are_mapped(make):
    srv = make()
    status, _, _ = srv.request(
        "POST",
        "/v1/chat/completions",
        {
            "model": "earnedroute/auto",
            "max_completion_tokens": 77,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": "Be brief."},
                {"role": "user", "content": [{"type": "text", "text": "part one"}]},
            ],
        },
    )
    assert status == 200
    sent = srv.provider.calls[-1]
    assert sent.system == "Be brief." and sent.max_tokens == 77 and sent.temperature == 0.2
    assert sent.messages[0].role == "user" and sent.messages[0].content == "part one"
    srv.chat(max_tokens=33)
    assert srv.provider.calls[-1].max_tokens == 33


def test_tool_call_round_trip(make):
    srv = make()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Weather for a city",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]
    srv.provider.script["small"].append(
        {
            "text": "",
            "stop_reason": STOP_TOOL_USE,
            "tool_calls": (ToolCall(id="call_1", name="get_weather", arguments={"city": "Rome"}),),
        }
    )
    status, _, body = srv.chat(content="Weather in Rome?", tools=tools)
    assert status == 200
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    call = choice["message"]["tool_calls"][0]
    assert call == {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": json.dumps({"city": "Rome"})},
    }
    assert srv.provider.calls[-1].tools[0].name == "get_weather"

    messages = [
        {"role": "user", "content": "Weather in Rome?"},
        choice["message"],
        {"role": "tool", "tool_call_id": "call_1", "content": "sunny, 21 C"},
    ]
    status, _, text = srv.request(
        "POST", "/v1/chat/completions", {"model": "earnedroute/auto", "messages": messages, "tools": tools}
    )
    assert status == 200
    sent = srv.provider.calls[-1].messages
    assert [m.role for m in sent] == ["user", "assistant", "tool"]
    assert sent[1].tool_calls[0].arguments == {"city": "Rome"}
    assert (sent[2].tool_call_id, sent[2].name, sent[2].content) == ("call_1", "get_weather", "sunny, 21 C")
    assert json.loads(text)["choices"][0]["message"]["content"] == "reply from small"


def test_task_type_explicit_route_and_unknown_model(make):
    srv = make()
    assert srv.chat("earnedroute/extraction")[1]["x-earnedroute-route"] == "other"
    _, headers, body = srv.chat("large")
    assert headers["x-earnedroute-route"] == "large" and headers["x-earnedroute-reason"] == "explicit route"
    assert body["model"] == "large"
    status, _, body = srv.chat("gpt-unknown")
    assert status == 404
    assert body["error"]["code"] == "model_not_found" and body["error"]["type"] == "invalid_request_error"
    assert "gpt-unknown" in body["error"]["message"]
    status, _, body = srv.chat("earnedroute/nonsense")
    assert status == 404


def test_pin_from_policy_wins(tmp_path):
    srv = Server(tmp_path)
    srv.proxy.policy = Policy(pins={"reasoning": "large"})
    try:
        _, headers, _ = srv.chat()
        assert headers["x-earnedroute-route"] == "large" and headers["x-earnedroute-reason"] == "pin for reasoning"
    finally:
        srv.close()


def test_models_and_healthz(make):
    srv = make()
    status, _, text = srv.request("GET", "/v1/models")
    ids = [m["id"] for m in json.loads(text)["data"]]
    assert status == 200
    assert ids[0] == "earnedroute/auto" and "earnedroute/coding" in ids
    assert {"small", "large", "other"} <= set(ids)
    status, _, text = srv.request("GET", "/healthz")
    assert status == 200 and json.loads(text)["status"] == "ok"


def _sse(text):
    return [line[len("data: ") :] for line in text.split("\n\n") if line.startswith("data: ")]


def test_simulated_streaming_format(make):
    srv = make()
    status, headers, text = srv.chat(stream=True, stream_options={"include_usage": True})
    assert status == 200 and headers["content-type"] == "text/event-stream"
    assert headers["x-earnedroute-route"] == "small"
    events = _sse(text)
    assert events[-1] == "[DONE]"
    first, finish, usage = (json.loads(e) for e in events[:-1])
    assert first["object"] == "chat.completion.chunk"
    assert first["choices"][0]["delta"] == {"role": "assistant", "content": "reply from small"}
    assert first["choices"][0]["finish_reason"] is None
    assert finish["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
    assert usage["usage"]["total_tokens"] == 30 and usage["choices"] == []
    assert len({first["id"], finish["id"], usage["id"]}) == 1


def test_budget_exhausted_makes_no_upstream_call(make):
    srv = make(budget=0.0)
    status, headers, body = srv.chat()
    assert status == 429
    assert body["error"]["code"] == "budget_exhausted" and "budget" in body["error"]["message"]
    assert srv.provider.calls == []
    assert srv.audit()[-1].data["status"] == 429


def test_budget_is_server_wide(make):
    srv = make(budget=0.00012)  # each call costs 0.00005; the third does not fit at its estimate
    statuses = [srv.chat(max_tokens=20)[0] for _ in range(4)]
    assert statuses == [200, 200, 429, 429]
    assert len(srv.provider.calls) == 2
    assert srv.proxy.breaker.spent_usd <= 0.00012


def test_failover_to_next_candidate(make):
    srv = make()
    srv.provider.script["small"] += [ProviderError("upstream broke", status_code=500, retryable=True)] * 3
    status, headers, body = srv.chat()
    assert status == 200
    assert headers["x-earnedroute-route"] == "large"
    assert headers["x-earnedroute-reason"] == "roster_default for reasoning, failover from small"
    attempts = srv.audit()[-1].data["attempts"]
    assert [a["outcome"] for a in attempts] == ["error", "error", "error", "ok"]


def test_truncation_retry_doubles_the_default_limit(make):
    srv = make(config=ServeConfig(default_max_tokens=100))
    srv.provider.script["small"].append({"truncated": True, "stop_reason": STOP_MAX_TOKENS})
    status, _, body = srv.chat()
    assert status == 200 and body["choices"][0]["finish_reason"] == "stop"
    assert [c.max_tokens for c in srv.provider.calls] == [100, 200]


def test_client_limit_is_respected_when_cut_off(make):
    srv = make()
    srv.provider.script["small"].append({"truncated": True, "stop_reason": STOP_MAX_TOKENS})
    status, _, body = srv.chat(max_tokens=50)
    assert body["choices"][0]["finish_reason"] == "length"
    assert [c.max_tokens for c in srv.provider.calls] == [50]


CASCADE = {
    "empty": ({"text": "  "}, {}),
    "refusal": ({"text": "I'm sorry, but I can't help with that."}, {}),
    "truncated": ({"text": "half a rep", "truncated": True, "stop_reason": STOP_MAX_TOKENS}, {"max_tokens": 50}),
    "invalid_json": ({"text": "not json {"}, {"response_format": {"type": "json_object"}}),
}


@pytest.mark.parametrize("rule", list(CASCADE))
def test_cascade_escalates_on_each_heuristic(make, rule):
    reply, extra = CASCADE[rule]
    srv = make(config=ServeConfig(verify="heuristic"))
    srv.provider.script["small"].append(reply)
    if rule == "invalid_json":
        srv.provider.script["large"].append({"text": '{"ok": true}'})
    status, headers, body = srv.chat(**extra)
    assert status == 200
    assert headers["x-earnedroute-route"] == "large"
    assert headers["x-earnedroute-escalated"] == "true"
    assert headers["x-earnedroute-reason"] == f"escalated from small ({rule})"
    assert headers["x-earnedroute-cost-usd"] == "0.000300"  # 0.00005 on small + 0.00025 on large
    assert [c.model for c in srv.provider.calls] == ["small", "large"]
    with Memory(srv.db) as memory:
        recent = {r: Ledger(memory).recent(r, "reasoning") for r in ("small", "large")}
    assert recent["large"] == ["good"]
    assert recent["small"] == ([] if rule == "truncated" else ["bad"])
    entry = srv.audit()[-1].data
    assert entry["escalated_from"] == ["small"] and entry["checks"] == [f"small: {rule}"]


def test_cascade_is_off_by_default_and_records_no_ledger(make):
    srv = make()
    srv.provider.script["small"].append({"text": ""})
    _, headers, body = srv.chat()
    assert headers["x-earnedroute-route"] == "small" and headers["x-earnedroute-escalated"] == "false"
    with Memory(srv.db) as memory:
        assert Ledger(memory).rows() == []


def test_cascade_stops_after_max_escalations(make):
    srv = make(config=ServeConfig(verify="heuristic", max_escalations=0))
    srv.provider.script["small"].append({"text": ""})
    _, headers, _ = srv.chat()
    assert headers["x-earnedroute-route"] == "small" and len(srv.provider.calls) == 1


def test_heuristic_rules():
    def resp(text, **kw):
        return CompletionResponse(text=text, model="m", input_tokens=1, output_tokens=1, **kw)

    assert heuristic_failure(resp("fine"), False) is None
    assert heuristic_failure(resp('```json\n{"a": 1}\n```'), True) is None
    assert heuristic_failure(resp("I can\u2019t assist with that"), False) == "refusal"
    assert heuristic_failure(resp("", tool_calls=(ToolCall("1", "t"),)), False) is None


def test_token_required_for_non_local_bind(monkeypatch, capsys):
    with pytest.raises(ServeConfigError):
        make_server(Proxy.__new__(Proxy), "0.0.0.0", 0)
    monkeypatch.delenv("EARNEDROUTE_SERVE_TOKEN", raising=False)
    assert main(["serve", "--host", "0.0.0.0", "--mock"]) == 2
    assert "EARNEDROUTE_SERVE_TOKEN" in capsys.readouterr().err


def test_token_checked_when_set(make):
    srv = make(token="s3cret-token-value")
    status, _, body = srv.chat()
    assert status == 401 and json.loads(json.dumps(body))["error"]["code"] == "invalid_api_key"
    status, _, _ = srv.request(
        "POST",
        "/v1/chat/completions",
        {"model": "earnedroute/auto", "messages": [{"role": "user", "content": "x"}]},
        headers={"authorization": "Bearer wrong"},
    )
    assert status == 401
    assert srv.request("GET", "/v1/models", headers={"authorization": "Bearer wrong"})[0] == 401
    status, _, _ = srv.request(
        "POST",
        "/v1/chat/completions",
        {"model": "earnedroute/auto", "messages": [{"role": "user", "content": "x"}]},
        headers={"authorization": "Bearer s3cret-token-value"},
    )
    assert status == 200
    assert srv.provider.calls and len(srv.provider.calls) == 1


def test_body_size_limit(make):
    srv = make(config=ServeConfig(max_body_bytes=200))
    status, _, text = srv.request("POST", "/v1/chat/completions", raw=b"{" + b" " * 300 + b"}")
    assert status == 413 and json.loads(text)["error"]["code"] == "body_too_large"
    assert srv.provider.calls == []


def test_bad_requests_are_openai_errors(make):
    srv = make()
    status, _, text = srv.request("POST", "/v1/chat/completions", raw=b"not json")
    assert status == 400 and json.loads(text)["error"]["code"] == "invalid_json"
    status, _, body = srv.chat(n=2)
    assert status == 400 and "'n'" in body["error"]["message"]


def test_audit_entries_hold_no_prompt_or_reply_text(make):
    srv = make()
    srv.chat(content=SECRET_PROMPT)
    srv.chat("gpt-unknown", content=SECRET_PROMPT)
    entries = srv.audit()
    assert [e.data["status"] for e in entries] == [200, 404]
    first = entries[0].data
    for key in ("route", "reason", "input_tokens", "output_tokens", "cost_usd", "latency_ms", "status"):
        assert key in first
    dump = sqlite3.connect(srv.db).iterdump()
    everything = "\n".join(dump)
    assert SECRET_PROMPT not in everything and "reply from small" not in everything


def test_no_api_key_in_error_bodies(make):
    env = {"OPENAI_API_KEY": FAKE_KEY}
    srv = make(env=env)
    srv.provider.script["small"].append(AuthError(f"rejected key {FAKE_KEY}", status_code=401))
    srv.provider.script["large"].append(ProviderError(f"boom with {FAKE_KEY}", status_code=500))
    srv.provider.script["other"].append(ProviderError(f"boom with {FAKE_KEY}", status_code=500))
    status, headers, body = srv.chat()
    assert status == 502
    text = json.dumps(body) + json.dumps(headers)
    assert FAKE_KEY not in text and "rejected key" not in text
    assert body["error"]["code"] == "upstream_failed" and "small: auth_error" in body["error"]["message"]
    assert "Traceback" not in text
    everything = "\n".join(sqlite3.connect(srv.db).iterdump())
    assert FAKE_KEY not in everything


def test_unexpected_exception_is_a_plain_500(make):
    srv = make()
    srv.provider.script["small"].append(RuntimeError(f"internal detail {FAKE_KEY}"))
    status, _, body = srv.chat()
    assert status == 500 and body["error"]["code"] == "internal_error"
    assert FAKE_KEY not in json.dumps(body) and "internal detail" not in json.dumps(body)


def test_anthropic_messages_endpoint(make):
    srv = make()
    srv.provider.script["large"].append(
        {
            "text": "Checking.",
            "stop_reason": STOP_TOOL_USE,
            "tool_calls": (ToolCall(id="tu_1", name="lookup", arguments={"q": "x"}),),
        }
    )
    body = {
        "model": "large",
        "max_tokens": 64,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "Find x"}],
        "tools": [{"name": "lookup", "description": "look up", "input_schema": {"type": "object"}}],
    }
    status, headers, text = srv.request("POST", "/v1/messages", body)
    reply = json.loads(text)
    assert status == 200 and headers["x-earnedroute-route"] == "large"
    assert reply["type"] == "message" and reply["stop_reason"] == "tool_use"
    assert reply["content"] == [
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "tu_1", "name": "lookup", "input": {"q": "x"}},
    ]
    body["messages"] += [
        {"role": "assistant", "content": reply["content"]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "found"}]},
    ]
    body["stream"] = True
    status, headers, text = srv.request("POST", "/v1/messages", body)
    sent = srv.provider.calls[-1]
    assert sent.system == "Be brief." and sent.max_tokens == 64
    assert [m.role for m in sent.messages] == ["user", "assistant", "tool"]
    assert (sent.messages[2].name, sent.messages[2].content) == ("lookup", "found")
    names = [line[len("event: ") :] for line in text.split("\n") if line.startswith("event: ")]
    assert names == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    status, _, text = srv.request(
        "POST", "/v1/messages", {"model": "nope", "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}
    )
    assert status == 404 and json.loads(text)["error"]["type"] == "not_found_error"


def test_serve_config_from_policy_yaml(tmp_path):
    from earnedroute.proxy import load_serve_config

    path = tmp_path / "policy.yaml"
    path.write_text("default: auto\nserve:\n  verify: off\n  default_task_type: coding\n")
    config = load_serve_config(path)
    assert config.verify == "off" and config.default_task_type == "coding"
    path.write_text("serve:\n  verify: always\n")
    with pytest.raises(ServeConfigError):
        load_serve_config(path)
