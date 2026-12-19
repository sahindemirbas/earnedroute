import json

import httpx
import pytest

from earnedroute.providers import (
    AnthropicProvider,
    GeminiProvider,
    MockProvider,
    OllamaProvider,
    OpenAIProvider,
    configured_live_providers,
)
from earnedroute.providers.base import (
    AuthError,
    CompletionRequest,
    ProviderError,
    ProviderTimeout,
    RateLimitError,
)

REQ = CompletionRequest(model="model-x", prompt="Hello", system="Be brief", max_tokens=64, temperature=0.2)


def client_for(handler, seen):
    def wrapped(request):
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(wrapped))


def body(request):
    return json.loads(request.content)


def test_anthropic_mapping():
    seen = []
    reply = {
        "model": "model-x",
        "content": [{"type": "text", "text": "Hi there"}],
        "usage": {"input_tokens": 11, "output_tokens": 3},
    }
    p = AnthropicProvider(api_key="test-key", client=client_for(lambda r: httpx.Response(200, json=reply), seen))
    resp = p.complete(REQ)
    req = seen[0]
    assert str(req.url) == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == "test-key"
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert body(req) == {
        "model": "model-x",
        "max_tokens": 64,
        "system": "Be brief",
        "temperature": 0.2,
        "messages": [{"role": "user", "content": "Hello"}],
    }
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("Hi there", 11, 3)


def test_openai_mapping():
    seen = []
    reply = {
        "model": "model-x",
        "choices": [{"message": {"role": "assistant", "content": "Yo"}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2},
    }
    p = OpenAIProvider(api_key="test-key", client=client_for(lambda r: httpx.Response(200, json=reply), seen))
    resp = p.complete(REQ)
    req = seen[0]
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer test-key"
    sent = body(req)
    assert sent["messages"] == [{"role": "system", "content": "Be brief"}, {"role": "user", "content": "Hello"}]
    assert sent["max_completion_tokens"] == 64
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("Yo", 9, 2)


def test_gemini_mapping():
    seen = []
    reply = {
        "modelVersion": "model-x",
        "candidates": [{"content": {"parts": [{"text": "A"}, {"text": "B"}]}}],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 4, "thoughtsTokenCount": 5},
    }
    p = GeminiProvider(api_key="test-key", client=client_for(lambda r: httpx.Response(200, json=reply), seen))
    resp = p.complete(REQ)
    req = seen[0]
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1beta/models/model-x:generateContent"
    assert req.headers["x-goog-api-key"] == "test-key"
    sent = body(req)
    assert sent["contents"] == [{"role": "user", "parts": [{"text": "Hello"}]}]
    assert sent["systemInstruction"] == {"parts": [{"text": "Be brief"}]}
    assert sent["generationConfig"] == {"maxOutputTokens": 64, "temperature": 0.2}
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("AB", 7, 9)


def test_gemini_vertex_base_url_is_used_as_given():
    seen = []
    reply = {
        "candidates": [{"content": {"parts": [{"text": "A"}]}}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
    }
    base = "https://aiplatform.googleapis.com/v1/projects/my-project/locations/global/publishers/google/"
    p = GeminiProvider(
        api_key="test-key", base_url=base, client=client_for(lambda r: httpx.Response(200, json=reply), seen)
    )
    p.complete(REQ)
    assert str(seen[0].url) == (
        "https://aiplatform.googleapis.com/v1/projects/my-project/locations/global"
        "/publishers/google/models/model-x:generateContent"
    )
    assert seen[0].headers["x-goog-api-key"] == "test-key"


def test_ollama_mapping(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "localhost:9999")
    seen = []
    reply = {
        "model": "model-x",
        "message": {"role": "assistant", "content": "local"},
        "prompt_eval_count": 6,
        "eval_count": 8,
    }
    p = OllamaProvider(client=client_for(lambda r: httpx.Response(200, json=reply), seen))
    resp = p.complete(REQ)
    req = seen[0]
    assert str(req.url) == "http://localhost:9999/api/chat"
    sent = body(req)
    assert sent["stream"] is False
    assert sent["options"] == {"num_predict": 64, "temperature": 0.2}
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("local", 6, 8)


@pytest.mark.parametrize("cls", [AnthropicProvider, OpenAIProvider, GeminiProvider])
def test_http_error_mapping(cls):
    def make(handler):
        return cls(api_key="k", client=httpx.Client(transport=httpx.MockTransport(handler)))

    with pytest.raises(RateLimitError) as info:
        make(lambda r: httpx.Response(429, headers={"retry-after": "7"}, text="slow down")).complete(REQ)
    assert info.value.retry_after == 7.0
    with pytest.raises(AuthError):
        make(lambda r: httpx.Response(401, text="bad key")).complete(REQ)
    with pytest.raises(ProviderError) as info:
        make(lambda r: httpx.Response(503, text="overloaded")).complete(REQ)
    assert info.value.retryable
    with pytest.raises(ProviderError) as info:
        make(lambda r: httpx.Response(400, text="bad request")).complete(REQ)
    assert not info.value.retryable

    def timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(ProviderTimeout):
        make(timeout).complete(REQ)
    with pytest.raises(ProviderError, match="unexpected response shape"):
        make(lambda r: httpx.Response(200, json={"nothing": True})).complete(REQ)


@pytest.mark.parametrize("cls", [AnthropicProvider, OpenAIProvider, GeminiProvider])
def test_missing_key_fails_without_network(cls, monkeypatch):
    monkeypatch.delenv(cls.api_key_env, raising=False)

    def no_network(request):
        raise AssertionError("network must not be called")

    p = cls(client=httpx.Client(transport=httpx.MockTransport(no_network)))
    with pytest.raises(AuthError, match=cls.api_key_env):
        p.complete(REQ)


def test_configured_live_providers():
    assert configured_live_providers({"OPENAI_API_KEY": "x", "GEMINI_API_KEY": ""}) == {"openai"}


def test_mock_is_deterministic_and_labelled():
    a = MockProvider().complete(REQ)
    b = MockProvider().complete(REQ)
    c = MockProvider().complete(CompletionRequest(model="model-y", prompt="Hello"))
    assert a == b
    assert a.text != c.text
    assert a.simulated and "simulated" in a.text
    assert 1 <= a.output_tokens <= REQ.max_tokens


def test_base_url_env_references_are_filled_or_the_route_is_skipped():
    import pathlib

    from earnedroute.providers import build_providers, expand_base_url
    from earnedroute.roster import load_roster

    url = "https://example.test/v1/projects/${MY_PROJECT}/x"
    assert expand_base_url(url, {"MY_PROJECT": "p1"}) == ("https://example.test/v1/projects/p1/x", [])
    assert expand_base_url(url, {}) == (url, ["MY_PROJECT"])
    assert expand_base_url(None, {}) == (None, [])

    root = pathlib.Path(__file__).resolve().parents[1]
    roster = load_roster(root / "evals" / "roster_live.yaml")
    keys = {"ANTHROPIC_API_KEY": "a", "GEMINI_API_KEY": "g", "VERTEX_API_KEY": "v"}
    providers, skipped = build_providers(roster, env=keys)
    assert skipped == {"gemini-4-hydrogen": "missing variable for base_url: set GOOGLE_CLOUD_PROJECT"}
    providers, skipped = build_providers(roster, env={**keys, "GOOGLE_CLOUD_PROJECT": "p1"})
    assert not skipped
    vertex = providers[roster.get("gemini-4-hydrogen").provider_key]
    assert vertex.endpoint("gemini-4-hydrogen") == (
        "https://aiplatform.googleapis.com/v1/projects/p1/locations/global"
        "/publishers/google/models/gemini-4-hydrogen:generateContent"
    )
