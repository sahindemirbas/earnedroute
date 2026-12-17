import pytest

from earnedroute.budget import BudgetBreaker, BudgetExceeded, IterationLimitReached
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.providers import MockProvider

from .conftest import make_roster, route, simple_job


def test_breaker_check_charge_and_trip():
    b = BudgetBreaker(1.0, max_iterations=2)
    b.check(0.6)
    b.charge(0.6)
    assert b.remaining_usd == pytest.approx(0.4)
    with pytest.raises(BudgetExceeded):
        b.check(0.5)
    with pytest.raises(BudgetExceeded):  # stays tripped
        b.check(0.0)


def test_iteration_cap():
    b = BudgetBreaker(1.0, max_iterations=2)
    b.tick()
    b.tick()
    with pytest.raises(IterationLimitReached):
        b.tick()


def test_budget_trips_mid_run_with_clean_partial_result():
    # Output price 1000 USD/Mtok and max_tokens 100: each call is estimated at
    # about 0.1 USD and really costs 0.04 to 0.1 USD.
    roster = make_roster(route("pricey", "alpha", 1, 1.0, 1000.0, ["extraction"]))
    memory = Memory()
    orch = Orchestrator(roster, {"mock": MockProvider()}, memory=memory, review_enabled=False)
    result = orch.run(simple_job(5), budget_usd=0.25)
    statuses = [s.status for s in result.subtasks]
    assert result.status == "partial"
    assert result.stop_reason == "budget_exhausted"
    assert statuses[0] == "unreviewed"
    assert statuses[-1] == "not_run"
    assert result.spent_usd <= 0.25
    events = [e.event for e in memory.get_audit(result.run_id)]
    assert "budget_tripped" in events
    assert events[-1] == "run_finished"
    assert memory.get_run(result.run_id)["stop_reason"] == "budget_exhausted"


def test_iteration_cap_stops_run_and_counts_reviews(two_family_roster):
    orch = Orchestrator(two_family_roster, {"mock": MockProvider()})
    result = orch.run(simple_job(3), max_iterations=3)
    assert result.stop_reason == "iteration_cap"
    assert [s.status for s in result.subtasks] == ["done", "interrupted", "not_run"]
    assert result.iterations == 3
    assert result.status == "partial"


def test_retries_count_against_the_iteration_cap(two_family_roster):
    from earnedroute.providers import MockScenario

    provider = MockProvider({"a-small": MockScenario(timeout_times=5)})
    orch = Orchestrator(two_family_roster, {"mock": provider}, sleep=lambda s: None)
    result = orch.run(simple_job(1), max_iterations=2)
    assert result.stop_reason == "iteration_cap"
    assert result.subtasks[0].status == "interrupted"
