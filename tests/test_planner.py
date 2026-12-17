import pytest

from earnedroute.planner import Job, JobError, Planner, Subtask, load_job, parse_job

from .conftest import SAMPLE_JOB


def st(id_, deps=(), cap="extraction", difficulty="low"):
    return Subtask(id=id_, prompt="p", capability=cap, difficulty=difficulty, depends_on=tuple(deps))


def test_sample_job_orders_by_dependencies():
    job = load_job(SAMPLE_JOB)
    order = [s.id for s in Planner().plan(job)]
    assert order == ["extract", "analyse", "draft", "publish"]


def test_topological_order_is_stable():
    job = Job("j", "", (st("c", ["a"]), st("a"), st("b")))
    assert [s.id for s in Planner().plan(job)] == ["a", "c", "b"]


@pytest.mark.parametrize(
    "subtasks, message",
    [
        ((st("a", ["b"]), st("b", ["a"])), "cycle"),
        ((st("a", ["zzz"]),), "unknown subtask"),
        ((st("a"), st("a")), "duplicate"),
        ((st("a", difficulty="extreme"),), "difficulty"),
        ((st("a", cap="poetry"),), "not in the matrix"),
    ],
)
def test_invalid_plans(subtasks, message):
    with pytest.raises(JobError, match=message):
        Planner(capabilities=["extraction"]).plan(Job("j", "", subtasks))


def test_parse_job_validation():
    with pytest.raises(JobError, match="subtasks"):
        parse_job({"name": "x", "subtasks": []})
    with pytest.raises(JobError, match="budget_usd"):
        parse_job({"name": "x", "budget_usd": -1,
                   "subtasks": [{"id": "a", "prompt": "p", "capability": "c"}]})
