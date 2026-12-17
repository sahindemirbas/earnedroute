import pytest

from earnedroute.planner import JobError, Planner, Subtask, load_job, order_subtasks, parse_job

from .conftest import GOAL_JOB, SAMPLE_JOB


def st(sid, deps=(), task_type="extraction"):
    return Subtask(id=sid, prompt="p", task_type=task_type, depends_on=tuple(deps))


def test_sample_job_orders_by_dependencies():
    plan = Planner().plan(load_job(SAMPLE_JOB))
    ids = [s.id for s in plan]
    assert ids.index("extract") < ids.index("analyse") < ids.index("draft")


def test_topological_order_is_stable():
    plan = order_subtasks([st("c", ["a"]), st("a"), st("b")])
    assert [s.id for s in plan] == ["a", "c", "b"] or [s.id for s in plan] == ["a", "b", "c"]


@pytest.mark.parametrize("subtasks, message", [
    ([st("a"), st("a")], "duplicate"),
    ([st("a", ["zzz"])], "unknown"),
    ([st("a", ["b"]), st("b", ["a"])], "cycle"),
])
def test_invalid_plans(subtasks, message):
    with pytest.raises(JobError, match=message):
        order_subtasks(subtasks)


def test_unknown_task_type_is_rejected():
    with pytest.raises(JobError):
        Planner(["extraction"]).plan(parse_job({"name": "x", "subtasks": [
            {"id": "a", "task_type": "poetry", "prompt": "p"}]}))


def test_parse_job_validation():
    with pytest.raises(JobError, match="goal"):
        parse_job({"name": "x"})
    with pytest.raises(JobError, match="budget_usd"):
        parse_job({"name": "x", "goal": "g", "budget_usd": -1})
    job = load_job(GOAL_JOB)
    assert job.goal and not job.subtasks
