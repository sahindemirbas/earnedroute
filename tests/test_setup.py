"""Setup path for new users: init, config discovery, smoke diagnostics, OpenAI-compatible routes, library use."""

import json
import runpy

import httpx
import pytest
import yaml

from earnedroute.cli import main, run_smoke
from earnedroute.config import find_config, packaged_default
from earnedroute.providers import AuthError, OpenAICompatibleProvider, ProviderTimeout, build_providers
from earnedroute.providers.base import CompletionRequest, ProviderError
from earnedroute.roster import load_roster

from .conftest import ROOT, make_roster, route

NO_KEYS: dict[str, str] = {}


def test_packaged_defaults_match_repo_config():
    for kind, path in (
        ("roster", "config/roster.yaml"),
        ("policy", "config/policy.yaml"),
        ("sample_job", "examples/sample_job.yaml"),
    ):
        assert packaged_default(kind).read_text() == (ROOT / path).read_text()


def test_config_discovery_order(tmp_path):
    assert find_config("roster", cwd=tmp_path) == packaged_default("roster")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "roster.yaml").write_text("x")
    assert find_config("roster", cwd=tmp_path) == tmp_path / "config" / "roster.yaml"
    (tmp_path / "roster.yaml").write_text("x")
    assert find_config("roster", cwd=tmp_path) == tmp_path / "roster.yaml"
    assert find_config("roster", "other.yaml", cwd=tmp_path).name == "other.yaml"


def test_init_without_keys_writes_a_mock_setup_that_runs(tmp_path, monkeypatch, capsys):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)
    assert main(["init", "--dir", str(tmp_path / "proj")]) == 0
    assert "none (mock-only setup)" in capsys.readouterr().out
    proj = tmp_path / "proj"
    assert sorted(p.name for p in proj.iterdir()) == [
        ".env.example",
        ".gitignore",
        "job.yaml",
        "policy.yaml",
        "roster.yaml",
        "workspace",
        "workspace_job.yaml",
    ]
    assert ".env" in (proj / ".gitignore").read_text() and "*.db" in (proj / ".gitignore").read_text()
    roster = load_roster(proj / "roster.yaml")
    assert {r.provider for r in roster.routes} == {"mock"}
    monkeypatch.chdir(proj)  # discovery finds ./roster.yaml and ./policy.yaml
    assert main(["run", "job.yaml", "--mock", "--yes", "--db", "p.db"]) == 0
    assert main(["roster", "--check"]) == 0


def test_init_enables_routes_for_present_keys_and_never_writes_them(tmp_path):
    from earnedroute.scaffold import init_project

    env = {"ANTHROPIC_API_KEY": "sk-secret-value-1", "GEMINI_API_KEY": "g-secret-value-2"}
    report = init_project(tmp_path, env=env)
    assert report.live_enabled == ["gemini-3.5-flash-lite", "claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
    roster = load_roster(tmp_path / "roster.yaml")
    assert roster.orchestrator == "claude-opus-5-5"
    for path in tmp_path.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text()
        assert "secret-value" not in text
    only_one = init_project(tmp_path / "b", env={"ANTHROPIC_API_KEY": "k"})
    assert any("one family" in n for n in only_one.notes)
    again = init_project(tmp_path, env=env)
    assert again.written == [] and again.notes


def test_init_flags(tmp_path):
    from earnedroute.scaffold import init_project

    env = {"OPENAI_API_KEY": "k", "OLLAMA_HOST": "http://localhost:11434"}
    report = init_project(tmp_path, env=env, openai_model="my-model", ollama_model="local-model")
    assert report.live_enabled == ["openai-my-model", "ollama-local-model"]
    assert init_project(tmp_path / "m", env=env, mock_only=True).live_enabled == []


def test_build_providers_explains_skipped_routes():
    roster = make_roster(
        route("m", "a", 1, 1, 1, ["extraction"]),
        route("live", "b", 1, 1, 1, ["extraction"], provider="anthropic", model_id="x"),
        route(
            "gw",
            "c",
            1,
            1,
            1,
            ["review"],
            provider="openai_compatible",
            base_url="http://gateway.example/v1x",
            api_key_env="GW_KEY",
            model_id="y",
        ),
    )
    providers, skipped = build_providers(roster, env=NO_KEYS)
    assert providers == {} and skipped["live"] == "missing key: set ANTHROPIC_API_KEY"
    assert skipped["gw"] == "missing key: set GW_KEY"
    providers, skipped = build_providers(roster, env={"GW_KEY": "k"})
    assert list(providers) == ["openai_compatible:gw"]
    assert providers["openai_compatible:gw"].base_url == "http://gateway.example/v1x"
    assert set(build_providers(roster, mock=True, env=NO_KEYS)[0]) == {"mock"}


def test_openai_compatible_request_and_response_shape():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "local-model",
                "choices": [{"message": {"content": "OK"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            },
        )

    provider = OpenAICompatibleProvider(
        None, base_url="http://localhost:8000", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    resp = provider.complete(CompletionRequest(model="local-model", prompt="hi", max_tokens=5))
    assert resp.text == "OK" and resp.input_tokens == 5 and resp.output_tokens == 1
    assert seen["url"].startswith("http://localhost:8000/") and seen["url"].endswith("/chat/completions")
    assert seen["body"]["max_tokens"] == 5 and seen["body"]["messages"][-1]["content"] == "hi"


def test_openai_compatible_route_requires_base_url():
    from earnedroute.roster import RosterError

    with pytest.raises(RosterError, match="base_url"):
        make_roster(route("gw", "c", 1, 1, 1, provider="openai_compatible", model_id="y"))


class Failing:
    def __init__(self, exc):
        self.exc = exc

    def complete(self, request):
        raise self.exc


def test_smoke_explains_failures():
    roster = make_roster(
        route("a", "x", 1, 1, 1, provider="anthropic", model_id="m1"),
        route("b", "y", 1, 1, 1, provider="gemini", model_id="m2"),
        route("c", "z", 1, 1, 1, provider="openai", model_id="m3"),
        route("d", "w", 1, 1, 1, provider="openai", model_id="m4", api_key_env="OTHER"),
    )
    providers = {
        "anthropic": Failing(AuthError("no", status_code=403)),
        "gemini": Failing(ProviderTimeout("slow")),
        "openai": Failing(ProviderError("nf", status_code=404)),
    }
    rows = {
        name: (result, detail) for name, result, detail in run_smoke(roster, providers, {"d": "missing key: set OTHER"})
    }
    assert rows["a"] == ("failed", "key rejected or not permitted (HTTP 403)")
    assert rows["b"] == ("failed", "timeout after 60 s")
    assert rows["c"][0] == "failed" and "not found or not permitted" in rows["c"][1]
    assert rows["d"] == ("skipped", "missing key: set OTHER")


def test_library_example_runs(tmp_path):
    module = runpy.run_path(str(ROOT / "examples" / "library_usage.py"))
    out = module["main"](str(tmp_path / "lib.db"))
    assert out["status"] == "completed" and out["ledger"]


def test_live_roster_texts_are_marked_as_assumptions():
    text = (ROOT / "evals" / "roster_live.yaml").read_text()
    assert "starting assumptions, not\n# measurements" in text
    assert yaml.safe_load(text)["orchestrator"] == "claude-opus-5-5"
