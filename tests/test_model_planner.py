import json

import pytest

from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import (
    Job,
    JobError,
    ModelPlanner,
    PlanningError,
    PlanValidationError,
    build_planning_prompt,
    load_job,
    parse_job,
    parse_plan,
)
from earnedroute.providers import MockProvider, MockScenario
from earnedroute.providers.mock import mock_plan

from .conftest import GOAL_JOB, make_matrix, model

CAPS = ["extraction", "reasoning", "drafting", "review"]


def plan_json(*subtasks, **extra):
    return json.dumps({"subtasks": list(subtasks), **extra})


def step(id_, cap="extraction", deps=(), **extra):
    return {"id": id_, "prompt": f"do {id_}", "capability": cap, "depends_on": list(deps), **extra}


def test_valid_plan_is_ordered_and_defaults_apply():
    text = "```json\n" + plan_json(step("b", "drafting", ["a"]), step("a")) + "\n```"
    plan = parse_plan(text, CAPS, max_subtasks=5)
    assert [s.id for s in plan] == ["a", "b"]
    assert plan[0].difficulty == "medium" and plan[0].action == "generate"


@pytest.mark.parametrize(
    "text, message",
    [
        ("no json here", "JSON object"),
        ("{not: json}", "not valid JSON"),
        (plan_json(step("a"), notes="x"), "exactly one field"),
        (plan_json(), "non-empty"),
        (plan_json(step("a", tool="rm")), "unknown fields"),
        (plan_json(step("a", "poetry")), "capability"),
        (plan_json(step("a", difficulty="extreme")), "difficulty"),
        (plan_json(step("a", deps=["b"]), step("b", deps=["a"])), "cycle"),
        (plan_json(step("a", deps=["ghost"])), "unknown subtask"),
        (plan_json(step("a"), step("a")), "duplicate"),
        (plan_json(step("a", action="Send Email!")), "action"),
        (plan_json(step("1bad")), "identifier"),
        (plan_json(*[step(f"s{i}") for i in range(4)]), "limit is 3"),
    ],
)
def test_invalid_plans_are_rejected(text, message):
    with pytest.raises(PlanValidationError, match=message):
        parse_plan(text, CAPS, max_subtasks=3)


def test_model_planner_retries_once_then_fails_clearly():
    replies = iter(["garbage", plan_json(step("a"))])
    rejected = []
    planner = ModelPlanner(lambda p: next(replies), CAPS, on_rejected=lambda *a: rejected.append(a))
    plan = planner.plan(Job("j", "a goal"))
    assert [s.id for s in plan] == ["a"]
    assert rejected[0][0] == 1

    prompts = []

    def always_bad(prompt):
        prompts.append(prompt)
        return "still garbage"

    with pytest.raises(PlanningError, match="after 2 attempts"):
        ModelPlanner(always_bad, CAPS).plan(Job("j", "a goal"))
    assert len(prompts) == 2 and "rejected" in prompts[1]


def test_planner_excludes_planning_capability_from_subtasks():
    planner = ModelPlanner(lambda p: "", CAPS + ["planning"])
    assert "planning" not in planner.capabilities


def test_mock_plan_is_deterministic_and_valid():
    prompt = build_planning_prompt(Job("j", "Write a menu note"), CAPS, 8)
    assert mock_plan(prompt) == mock_plan(prompt)
    plan = parse_plan(mock_plan(prompt), CAPS, 8)
    assert [s.id for s in plan] == ["gather", "analyse", "write"]
    assert len(parse_plan(mock_plan(build_planning_prompt(Job("j", "g"), CAPS, 2)), CAPS, 2)) == 2


def test_goal_only_job_parses_and_documents_load(tmp_path):
    job = load_job(GOAL_JOB)
    assert job.subtasks == () and job.documents[0].name == "stock_note.txt"
    (tmp_path / "doc.txt").write_text("hello", encoding="utf-8")
    parsed = parse_job({"name": "x", "goal": "g", "documents": ["doc.txt"]}, base_dir=tmp_path)
    assert parsed.documents[0].content == "hello"
    with pytest.raises(JobError, match="cannot read"):
        parse_job({"name": "x", "goal": "g", "documents": ["missing.txt"]}, base_dir=tmp_path)
    with pytest.raises(JobError, match="goal"):
        parse_job({"name": "x"})


def test_orchestrator_uses_model_plan_and_audits_it(two_family_matrix):
    memory = Memory()
    provider = MockProvider()
    job = Job("goal-job", "Summarise the week", budget_usd=1.0)
    result = Orchestrator(two_family_matrix, {"mock": provider}, memory=memory).run(job)
    assert result.plan_source == "model"
    assert result.planning.model == "b-large"  # cheapest model clearing 'planning' at medium
    assert result.planning.cost_usd > 0
    assert [s.subtask_id for s in result.subtasks] == ["gather", "analyse", "write"]
    assert result.status == "completed"
    total = result.planning.cost_usd + sum(s.cost_usd for s in result.subtasks)
    assert result.spent_usd == pytest.approx(total)
    events = memory.get_audit(result.run_id)
    assert "plan_accepted" in [e.event for e in events]
    assert any(e.event == "model_call" and e.data["purpose"] == "plan" for e in events)
    assert "_plan" in [row["subtask_id"] for row in memory.get_subtasks(result.run_id)]


def test_orchestrator_retries_invalid_plan_then_succeeds(two_family_matrix):
    memory = Memory()
    provider = MockProvider({"b-large": MockScenario(invalid_plan_times=1)})
    result = Orchestrator(two_family_matrix, {"mock": provider}, memory=memory).run(Job("j", "goal"))
    assert result.status == "completed"
    assert [e.event for e in memory.get_audit(result.run_id)].count("plan_rejected") == 1


def test_orchestrator_stops_cleanly_when_plan_stays_invalid(two_family_matrix):
    provider = MockProvider({"b-large": MockScenario(invalid_plan_times=5)})
    result = Orchestrator(two_family_matrix, {"mock": provider}).run(Job("j", "goal"))
    assert result.status == "failed"
    assert result.stop_reason == "planning_failed"
    assert result.subtasks == []
    assert result.planning.status == "failed"
    assert len(provider.calls) == 2  # one try plus one retry, nothing else runs


def test_planning_counts_against_budget():
    matrix = make_matrix(model("planner", "alpha", 1.0, 1000.0, planning=0.9, extraction=0.9))
    result = Orchestrator(matrix, {"mock": MockProvider()}).run(Job("j", "goal"), budget_usd=0.01)
    assert result.stop_reason == "budget_exhausted"
    assert result.status == "failed"


def test_no_planning_model_fails_clearly():
    matrix = make_matrix(model("worker", "alpha", 1.0, 1.0, extraction=0.9))
    result = Orchestrator(matrix, {"mock": MockProvider()}).run(Job("j", "goal"))
    assert result.stop_reason == "planning_failed"
    assert "no model can plan" in result.notes[-1]
