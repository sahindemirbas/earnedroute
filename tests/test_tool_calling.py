"""Native tool calling: outgoing payloads and parsed tool calls per vendor, via a mock transport.

The shapes are hand-written from the vendors' documentation, not recorded from live calls.
"""

from __future__ import annotations

import json

import httpx

from earnedroute.providers import (
    AnthropicProvider,
    GeminiProvider,
    MockProvider,
    MockScenario,
    OllamaProvider,
    OpenAICompatibleProvider,
    OpenAIProvider,
    final_turn,
    tool_turn,
)
from earnedroute.providers.base import CompletionRequest, Message, ToolCall, ToolSpec

TOOL = ToolSpec(
    "read_file", "Read a file.", {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
)
CALL = ToolCall(id="call_1", name="read_file", arguments={"path": "a.py"})
CONVO = (
    Message("user", "Fix the bug."),
    Message("assistant", "Reading first.", tool_calls=(CALL,)),
    Message("tool", "def f(): pass", tool_call_id="call_1", name="read_file"),
)
REQ = CompletionRequest(model="model-x", prompt="", system="Be careful", max_tokens=100, messages=CONVO, tools=(TOOL,))


def run(cls, reply, request=REQ, **kwargs):
    seen = []

    def handler(r):
        seen.append(r)
        return httpx.Response(200, json=reply)

    if cls is not OllamaProvider:
        kwargs["api_key"] = "test-key"
    provider = cls(client=httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)
    response = provider.complete(request)
    return json.loads(seen[0].content), response


def test_anthropic_tools():
    reply = {
        "model": "model-x",
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 50, "output_tokens": 20},
        "content": [
            {"type": "text", "text": "Now writing."},
            {"type": "tool_use", "id": "toolu_2", "name": "write_file", "input": {"path": "a.py", "content": "x"}},
        ],
    }
    sent, resp = run(AnthropicProvider, reply)
    assert sent["tools"] == [{"name": "read_file", "description": "Read a file.", "input_schema": TOOL.parameters}]
    assert sent["system"] == "Be careful"
    assert sent["messages"] == [
        {"role": "user", "content": "Fix the bug."},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Reading first."},
                {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "a.py"}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "def f(): pass"}]},
    ]
    assert resp.tool_calls == (ToolCall("toolu_2", "write_file", {"path": "a.py", "content": "x"}),)
    assert (resp.stop_reason, resp.text, resp.truncated) == ("tool_use", "Now writing.", False)


def test_anthropic_groups_tool_results_and_marks_errors():
    two = ToolCall(id="call_2", name="read_file", arguments={"path": "b.py"})
    convo = (
        Message("user", "Go"),
        Message("assistant", "", tool_calls=(CALL, two)),
        Message("tool", "ok", tool_call_id="call_1", name="read_file"),
        Message("tool", "error: missing", tool_call_id="call_2", name="read_file", is_error=True),
    )
    req = CompletionRequest(model="m", prompt="", messages=convo, tools=(TOOL,))
    reply = {"content": [{"type": "text", "text": "Done."}], "stop_reason": "end_turn", "usage": {}}
    sent, resp = run(AnthropicProvider, reply, req)
    assert sent["messages"][1]["content"][0]["type"] == "tool_use"  # no empty text block
    results = sent["messages"][2]["content"]
    assert [b["tool_use_id"] for b in results] == ["call_1", "call_2"] and results[1]["is_error"] is True
    assert resp.stop_reason == "end" and not resp.tool_calls
    _, cut = run(AnthropicProvider, {**reply, "stop_reason": "max_tokens"}, req)
    assert cut.truncated and cut.stop_reason == "max_tokens"


def test_openai_tools():
    reply = {
        "model": "model-x",
        "usage": {"prompt_tokens": 40, "completion_tokens": 9},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_9",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"pattern": "def f"}'},
                        },
                        {"id": "call_10", "type": "function", "function": {"name": "search", "arguments": "{not json"}},
                    ],
                },
            }
        ],
    }
    sent, resp = run(OpenAIProvider, reply)
    assert sent["tools"] == [
        {
            "type": "function",
            "function": {"name": "read_file", "description": "Read a file.", "parameters": TOOL.parameters},
        }
    ]
    assert sent["messages"] == [
        {"role": "system", "content": "Be careful"},
        {"role": "user", "content": "Fix the bug."},
        {
            "role": "assistant",
            "content": "Reading first.",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "def f(): pass"},
    ]
    assert resp.tool_calls[0] == ToolCall("call_9", "search", {"pattern": "def f"})
    assert resp.tool_calls[1].error and "not valid JSON" in resp.tool_calls[1].error
    assert resp.stop_reason == "tool_use" and resp.text == "" and resp.input_tokens == 40


def test_openai_compatible_tools():
    reply = {"choices": [{"finish_reason": "stop", "message": {"content": "All done."}}], "usage": {}}
    sent, resp = run(OpenAICompatibleProvider, reply, base_url="http://local.test")
    assert "tools" in sent and sent["max_tokens"] == 100 and sent["messages"][-1]["role"] == "tool"
    assert resp.text == "All done." and resp.stop_reason == "end" and not resp.tool_calls


def test_gemini_tools_and_thought_signature():
    reply = {
        "modelVersion": "model-x",
        "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 5},
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [
                        {"functionCall": {"name": "list_dir", "args": {"path": "."}}, "thoughtSignature": "sig-abc"}
                    ],
                },
            }
        ],
    }
    sent, resp = run(GeminiProvider, reply)
    assert sent["tools"] == [
        {"functionDeclarations": [{"name": "read_file", "description": "Read a file.", "parameters": TOOL.parameters}]}
    ]
    assert sent["systemInstruction"] == {"parts": [{"text": "Be careful"}]}
    assert sent["contents"] == [
        {"role": "user", "parts": [{"text": "Fix the bug."}]},
        {
            "role": "model",
            "parts": [{"text": "Reading first."}, {"functionCall": {"name": "read_file", "args": {"path": "a.py"}}}],
        },
        {
            "role": "user",
            "parts": [{"functionResponse": {"name": "read_file", "response": {"result": "def f(): pass"}}}],
        },
    ]
    call = resp.tool_calls[0]
    assert (call.name, call.arguments, call.extra) == ("list_dir", {"path": "."}, {"thoughtSignature": "sig-abc"})
    assert resp.stop_reason == "tool_use"
    # the signature goes back with the call on the next turn
    convo = (
        Message("user", "Go"),
        Message("assistant", "", tool_calls=(call,)),
        Message("tool", "a.py", tool_call_id=call.id, name="list_dir", is_error=True),
    )
    sent2, _ = run(GeminiProvider, reply, CompletionRequest(model="m", prompt="", messages=convo, tools=(TOOL,)))
    assert sent2["contents"][1]["parts"] == [
        {"functionCall": {"name": "list_dir", "args": {"path": "."}}, "thoughtSignature": "sig-abc"}
    ]
    assert sent2["contents"][2]["parts"][0]["functionResponse"]["response"] == {"error": "a.py"}


def test_ollama_tools():
    reply = {
        "model": "model-x",
        "done_reason": "stop",
        "prompt_eval_count": 12,
        "eval_count": 4,
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "b.py"}}}],
        },
    }
    sent, resp = run(OllamaProvider, reply, base_url="http://local.test")
    assert sent["tools"][0]["function"]["name"] == "read_file"
    assert sent["messages"][2] == {
        "role": "assistant",
        "content": "Reading first.",
        "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "a.py"}}}],
    }
    assert sent["messages"][3] == {"role": "tool", "content": "def f(): pass", "tool_name": "read_file"}
    assert resp.tool_calls == (ToolCall("call_0", "read_file", {"path": "b.py"}),)
    assert resp.stop_reason == "tool_use"


def test_plain_calls_send_no_tool_fields():
    plain = CompletionRequest(model="m", prompt="Hello")
    reply_a = {"content": [{"type": "text", "text": "Hi"}], "usage": {}}
    sent, resp = run(AnthropicProvider, reply_a, plain)
    assert "tools" not in sent and sent["messages"] == [{"role": "user", "content": "Hello"}]
    assert resp.tool_calls == () and resp.stop_reason == "end"
    sent, _ = run(OpenAIProvider, {"choices": [{"message": {"content": "Hi"}}]}, plain)
    assert "tools" not in sent and sent["messages"] == [{"role": "user", "content": "Hello"}]


def test_mock_agent_script_is_deterministic():
    script = (tool_turn(("write_file", {"path": "x.txt", "content": "1"})), final_turn("wrote x.txt"))
    mock = MockProvider({"model-x": MockScenario(agent_script=script)})
    first = mock.complete(
        CompletionRequest(model="model-x", prompt="", messages=(Message("user", "go"),), tools=(TOOL,))
    )
    assert first.tool_calls[0].name == "write_file" and first.stop_reason == "tool_use"
    convo = (
        Message("user", "go"),
        Message("assistant", "", tool_calls=first.tool_calls),
        Message("tool", "created", tool_call_id=first.tool_calls[0].id, name="write_file"),
    )
    second = mock.complete(CompletionRequest(model="model-x", prompt="", messages=convo, tools=(TOOL,)))
    assert not second.tool_calls and "wrote x.txt" in second.text and second.simulated
    again = MockProvider({"model-x": MockScenario(agent_script=script)}).complete(
        CompletionRequest(model="model-x", prompt="", messages=(Message("user", "go"),), tools=(TOOL,))
    )
    assert again == first
