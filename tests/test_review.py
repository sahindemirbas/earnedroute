import pytest

from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.providers import MockProvider, MockScenario
from earnedroute.review import parse_verdict, select_reviewers
from earnedroute.router import NoRouteError, Router

from .conftest import make_matrix, model, simple_job


def test_reviewer_comes_from_other_family(two_family_matrix):
    router = Router(two_family_matrix)
    reviewers = select_reviewers(router, two_family_matrix.get("a-small"), "low")
    assert reviewers and all(r.family == "beta" for r in reviewers)
    assert reviewers[0].name == "b-small"


def test_no_other_family_raises():
    matrix = make_matrix(model("only", "alpha", 1, 1, extraction=0.9, review=0.9))
    with pytest.raises(NoRouteError):
        select_reviewers(Router(matrix), matrix.get("only"), "low")


def test_run_without_other_family_reports_it_and_does_not_self_review():
    matrix = make_matrix(model("only", "alpha", 1, 1, extraction=0.9, review=0.9))
    provider = MockProvider()
    memory = Memory()
    result = Orchestrator(matrix, {"mock": provider}, memory=memory).run(simple_job(1))
    sub = result.subtasks[0]
    assert sub.status == "unreviewed"
    assert sub.review_status == "no_other_family"
    assert sub.reviewer is None
    assert "not reviewed" in sub.review_notes
    assert len(provider.calls) == 1  # no review call was made
    assert "review_skipped" in [e.event for e in memory.get_audit(result.run_id)]


def test_wrong_answer_fails_review_and_escalates(two_family_matrix):
    provider = MockProvider({"a-small": MockScenario(wrong_answer_times=1)})
    memory = Memory()
    orch = Orchestrator(two_family_matrix, {"mock": provider}, memory=memory)
    result = orch.run(simple_job(1))
    sub = result.subtasks[0]
    assert sub.status == "done"
    assert sub.model == "b-small"  # next cheapest after the rejected model
    assert sub.reviewer is not None
    assert two_family_matrix.get(sub.reviewer).family == "alpha"
    events = [e.event for e in memory.get_audit(result.run_id)]
    assert "revision" in events
    verdicts = [e.data["verdict"] for e in memory.get_audit(result.run_id) if e.event == "review"]
    assert verdicts == ["failed", "passed"]


def test_review_failed_after_revision_cap(two_family_matrix):
    provider = MockProvider({n: MockScenario(wrong_answer_times=9) for n in two_family_matrix.names()})
    result = Orchestrator(two_family_matrix, {"mock": provider}, max_revisions=1).run(simple_job(1))
    assert result.subtasks[0].status == "review_failed"
    assert result.status == "failed"


def test_parse_verdict():
    assert parse_verdict("VERDICT: PASS\nlooks fine").passed
    v = parse_verdict("Thoughts first\n**Verdict: fail**\nwrong number")
    assert not v.passed and v.notes == "wrong number"
    missing = parse_verdict("I think it is fine")
    assert not missing.passed and not missing.parsed
