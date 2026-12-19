"""A reply cut off at max_tokens is detected, retried once with a larger limit, and never graded."""

import json

import pytest

from earnedroute.approval import Policy, PolicyError
from earnedroute.memory import Memory
from earnedroute.orchestrator import PLAN_MAX_TOKENS, Orchestrator
from earnedroute.planner import (
    DEFAULT_SUBTASK_MAX_TOKENS,
    Job,
    PlanValidationError,
    parse_assignment,
    parse_job,
)
from earnedroute.providers import AnthropicProvider, GeminiProvider, MockProvider, MockScenario, OllamaProvider
from earnedroute.providers.base import CompletionRequest
from earnedroute.providers.openai import OpenAICompatibleProvider, OpenAIProvider
from earnedroute.selection import RouteSelector

from .conftest import simple_job

REQ = CompletionRequest(model="m", prompt="p", max_tokens=10)
AUTO = {"generate": "auto", "tool": "auto"}


@pytest.mark.parametrize("stop, truncated", [("max_tokens", True), ("end_turn", False), (None, False)])
def test_anthropic_truncated_flag(stop, truncated):
    data = {
        "content": [{"type": "text", "text": "def f("}],
        "stop_reason": stop,
        "usage": {"input_tokens": 1, "output_tokens": 10},
    }
    assert AnthropicProvider(api_key="k").parse_response(data, REQ).truncated is truncated


@pytest.mark.parametrize("reason, truncated", [("MAX_TOKENS", True), ("STOP", False)])
def test_gemini_truncated_flag(reason, truncated):
    data = {
        "candidates": [{"content": {"parts": [{"text": "half"}]}, "finishReason": reason}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 10},
    }
    assert GeminiProvider(api_key="k").parse_response(data, REQ).truncated is truncated


def test_gemini_truncated_with_no_content_parts():
    # Thinking can use the whole limit, leaving a candidate with no parts at all.
    data = {"candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}]}
    resp = GeminiProvider(api_key="k").parse_response(data, REQ)
    assert resp.truncated and resp.text == ""


@pytest.mark.parametrize("cls", [OpenAIProvider, OpenAICompatibleProvider])
@pytest.mark.parametrize("reason, truncated", [("length", True), ("stop", False)])
def test_openai_truncated_flag(cls, reason, truncated):
    data = {
        "choices": [{"message": {"content": "half"}, "finish_reason": reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 10},
    }
    provider = cls(api_key="k", base_url="http://local.test")
    assert provider.parse_response(data, REQ).truncated is truncated


@pytest.mark.parametrize("reason, truncated", [("length", True), ("stop", False)])
def test_ollama_truncated_flag(reason, truncated):
    data = {"message": {"content": "half"}, "done_reason": reason, "eval_count": 10}
    assert OllamaProvider(base_url="http://local.test").parse_response(data, REQ).truncated is truncated


def test_mock_truncation_is_scriptable():
    provider = MockProvider({"m": MockScenario(truncate_times=1)})
    first, second = provider.complete(REQ), provider.complete(REQ)
    assert first.truncated and first.output_tokens == REQ.max_tokens and not second.truncated
    below = MockProvider({"m": MockScenario(truncate_below=50)})
    assert below.complete(REQ).truncated
    assert not below.complete(CompletionRequest(model="m", prompt="p", max_tokens=50)).truncated


def _events(memory, run_id, name):
    return [e for e in memory.get_audit(run_id) if e.event == name]


def test_truncated_output_is_retried_once_with_double_limit(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(truncate_times=1)})
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": provider}, memory=memory).run(simple_job(1))
    res = result.subtasks[0]
    assert res.status == "done" and res.grades == {"a-small": "good"}
    produce = [c.max_tokens for c in provider.calls if c.model == "a-small"]
    assert produce == [100, 200]
    (event,) = _events(memory, result.run_id, "output_truncated")
    assert event.data["max_tokens"] == 100 and event.data["retry_max_tokens"] == 200


def test_still_truncated_is_not_reviewed_graded_or_escalated(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(truncate_times=10)})
    memory = Memory()
    orch = Orchestrator(two_family_roster, {"mock": provider}, memory=memory)
    result = orch.run(simple_job(1))
    res = result.subtasks[0]
    assert res.status == "truncated" and res.grades == {} and res.escalated_from is None
    assert res.review_status == "not_reviewed" and "raise max_tokens" in res.error
    assert all(c.model == "a-small" for c in provider.calls)  # no reviewer, no escalation route
    assert orch.ledger.recent("a-small", "extraction") == []
    assert not _events(memory, result.run_id, "ledger_outcome")
    assert any("max_tokens=200" in n for n in result.notes)
    assert result.status == "failed"


def test_truncation_retry_is_capped_by_policy(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(truncate_times=10)})
    policy = Policy(actions=AUTO, max_output_tokens=150)
    Orchestrator(two_family_roster, {"mock": provider}, policy=policy).run(simple_job(1))
    assert [c.max_tokens for c in provider.calls] == [100, 150]
    at_cap = MockProvider({"a-small": MockScenario(truncate_times=10)})
    Orchestrator(two_family_roster, {"mock": at_cap}, policy=Policy(actions=AUTO, max_output_tokens=100)).run(
        simple_job(1)
    )
    assert [c.max_tokens for c in at_cap.calls] == [100]  # no room to grow, no retry


def test_truncated_review_counts_as_unreviewed_not_failed(two_family_roster):
    provider = MockProvider({"b-small": MockScenario(truncate_below=100_000)})
    orch = Orchestrator(two_family_roster, {"mock": provider})
    res = orch.run(simple_job(1)).subtasks[0]
    assert res.status == "unreviewed" and res.review_status == "reviewer_truncated"
    assert res.grades == {} and orch.ledger.recent("a-small", "extraction") == []


def test_truncated_plan_is_retried_then_falls_back(two_family_roster):
    provider = MockProvider({"a-large": MockScenario(truncate_below=100_000)})
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": provider}, memory=memory).run(
        Job(name="g", goal="Summarise a delivery.", subtasks=())
    )
    assert result.plan_source == "fallback"
    plan_calls = [c.max_tokens for c in provider.calls if c.model == "a-large" and "Assignment request" in c.prompt]
    assert plan_calls == [PLAN_MAX_TOKENS, min(2 * PLAN_MAX_TOKENS, 4000)]
    assert "cut off" in result.planning.error


def test_plan_may_set_max_tokens_in_range(two_family_roster):
    selector = RouteSelector(two_family_roster)

    def plan(**extra):
        return json.dumps(
            {
                "subtasks": [
                    {
                        "id": "s",
                        "task_type": "extraction",
                        "route": "a-small",
                        "brief": "b",
                        "reason": "r",
                        "depends_on": [],
                        "action": "generate",
                        **extra,
                    }
                ]
            }
        )

    assert parse_assignment(plan(), selector, 8)[0].max_tokens == DEFAULT_SUBTASK_MAX_TOKENS
    assert parse_assignment(plan(max_tokens=900), selector, 8)[0].max_tokens == 900
    for bad in (50, 5000, "800", True):
        with pytest.raises(PlanValidationError, match="max_tokens"):
            parse_assignment(plan(max_tokens=bad), selector, 8)


def test_defaults_and_policy_cap():
    job = parse_job({"name": "j", "subtasks": [{"id": "a", "prompt": "p", "task_type": "extraction"}]})
    assert job.subtasks[0].max_tokens == DEFAULT_SUBTASK_MAX_TOKENS == 1500
    assert PLAN_MAX_TOKENS >= 2500  # room for an eight subtask plan
    assert Policy.from_dict({}).max_output_tokens == 4000
    assert Policy.from_dict({"max_output_tokens": 6000}).max_output_tokens == 6000
    with pytest.raises(PolicyError):
        Policy.from_dict({"max_output_tokens": 0})


def test_review_call_uses_the_policy_review_limit(two_family_roster):
    provider = MockProvider()
    Orchestrator(two_family_roster, {"mock": provider}, policy=Policy(actions=AUTO)).run(simple_job(1))
    assert [c.max_tokens for c in provider.calls if c.model == "b-small"] == [1500]
    custom = MockProvider()
    Orchestrator(two_family_roster, {"mock": custom}, policy=Policy(actions=AUTO, review_max_tokens=900)).run(
        simple_job(1)
    )
    assert [c.max_tokens for c in custom.calls if c.model == "b-small"] == [900]


def test_review_limit_is_configurable_in_policy_yaml():
    from earnedroute.approval import load_policy

    from .conftest import POLICY_YAML

    assert Policy.from_dict({}).review_max_tokens == 1500
    assert Policy.from_dict({"review_max_tokens": 2000}).review_max_tokens == 2000
    assert load_policy(POLICY_YAML).review_max_tokens == 1500
    with pytest.raises(PolicyError):
        Policy.from_dict({"review_max_tokens": 0})
