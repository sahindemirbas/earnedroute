"""Roster loading, route selection, orchestrator assignment, review, ledger and escalation."""

import json

import pytest

from earnedroute.approval import Policy, PolicyError
from earnedroute.ledger import BAD, GOOD, OK, Ledger, is_demoted
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import AssignmentPlanner, Job, PlanningError, PlanValidationError, parse_assignment
from earnedroute.providers import MockProvider, MockScenario
from earnedroute.review import parse_verdict
from earnedroute.roster import RosterError, load_roster, parse_roster
from earnedroute.selection import NoRouteError, RouteSelector

from .conftest import LIVE_ROSTER_YAML, ROSTER_YAML, make_roster, route, simple_job

GOAL = Job(name="g", goal="Summarise a supplier delivery and draft a note.", subtasks=())


# Roster


def test_committed_rosters_load():
    mock = load_roster(ROSTER_YAML)
    assert mock.orchestrator == "mock-large-a"
    assert not any(r.enabled for r in mock.routes if r.provider != "mock")
    live = load_roster(LIVE_ROSTER_YAML)
    assert {r.model_id for r in live.routes} == {
        "gemini-4-hydrogen",
        "gemini-3.5-flash-lite",
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5-5",
    }
    assert live.get("claude-haiku-5-5").input_cost_per_mtok == 0.10
    assert live.orchestrator == "claude-opus-5-5"


def test_roster_has_no_numeric_scores():
    with pytest.raises(RosterError):
        parse_roster({"routes": [{**route("x", "a", 1, 1, 1, ["extraction"]), "scores": {"extraction": 0.9}}]})


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"default_for": ["poetry"]}, "poetry"),
        ({"tier": 0}, "tier"),
        ({"escalate_to": "nobody"}, "nobody"),
        ({"provider": "acme"}, "provider"),
    ],
)
def test_roster_validation_messages(bad, message):
    with pytest.raises(RosterError, match=message):
        parse_roster({"routes": [{**route("x", "a", 1, 1, 1, ["extraction"]), **bad}]})


def test_per_route_timeout_default_and_override():
    roster = make_roster(route("x", "a", 1, 1, 1), route("y", "b", 1, 1, 1, timeout_s=5))
    assert roster.get("x").timeout_s == 60.0 and roster.get("y").timeout_s == 5.0


# Selection


def test_fallback_uses_roster_default_in_tier_order(two_family_roster):
    sel = RouteSelector(two_family_roster)
    assert sel.choose("extraction") == (two_family_roster.get("a-small"), "roster_default")
    assert sel.choose("reasoning")[0].name == "b-large"


def test_pin_wins_over_roster_and_demotion(two_family_roster):
    memory = Memory()
    ledger = Ledger(memory)
    for _ in range(4):
        ledger.record("a-large", "extraction", BAD)
    sel = RouteSelector(two_family_roster, ledger=ledger, pins={"extraction": "a-large"})
    assert sel.choose("extraction") == (two_family_roster.get("a-large"), "pin")
    assert sel.assignment_errors("extraction", "a-large") == []


def test_demoted_route_is_skipped_for_that_task_type_only(two_family_roster):
    ledger = Ledger(Memory())
    for grade in (BAD, GOOD, BAD, BAD):
        ledger.record("a-small", "coding", grade)
    assert ledger.is_demoted("a-small", "coding") and not ledger.is_demoted("a-small", "extraction")
    sel = RouteSelector(two_family_roster, ledger=ledger)
    assert sel.choose("coding")[0].name != "a-small"
    assert sel.choose("extraction")[0].name == "a-small"
    assert sel.assignment_errors("coding", "a-small")


def test_demotion_rule_window():
    assert is_demoted([BAD, BAD, BAD])
    assert not is_demoted([BAD, BAD, OK, GOOD])
    assert is_demoted([GOOD, BAD, BAD, BAD])
    assert not is_demoted([BAD, BAD])


def test_ledger_reset_and_recovery(two_family_roster):
    ledger = Ledger(Memory())
    for _ in range(3):
        ledger.record("a-small", "coding", BAD)
    assert ledger.demotions() == {"a-small": {"coding"}}
    assert ledger.reset("a-small", "coding") == 3
    assert ledger.demotions() == {}


def test_escalation_prefers_escalate_to_then_next_tier(two_family_roster):
    sel = RouteSelector(two_family_roster)
    assert sel.escalation(two_family_roster.get("a-small"), "coding").name == "a-large"
    assert (
        sel.escalation(two_family_roster.get("b-small"), "extraction") is None
        or sel.escalation(two_family_roster.get("b-small"), "extraction").tier >= 1
    )


def test_reviewers_come_from_another_family(two_family_roster):
    sel = RouteSelector(two_family_roster)
    assert {r.family for r in sel.reviewers(two_family_roster.get("a-small"))} == {"beta"}


def test_unavailable_provider_is_not_usable():
    roster = make_roster(
        route("live", "x", 1, 1, 1, ["extraction"], provider="openai"), route("m", "y", 2, 1, 1, ["extraction"])
    )
    sel = RouteSelector(roster, available_providers={"mock"})
    assert sel.choose("extraction")[0].name == "m"
    with pytest.raises(NoRouteError):
        RouteSelector(roster, available_providers=set()).choose("extraction")


def test_policy_pins_validated():
    assert Policy.from_dict({"pins": {"coding": "a-large"}}).pins == {"coding": "a-large"}
    with pytest.raises(PolicyError):
        Policy.from_dict({"pins": ["coding"]})


# Orchestrator assignment


def plan_text(*items):
    keys = ("id", "task_type", "route", "brief", "reason")
    return json.dumps({"subtasks": [dict(zip(keys, i, strict=True)) for i in items]})


def test_assignment_plan_is_validated_strictly(two_family_roster):
    sel = RouteSelector(two_family_roster)
    plan = parse_assignment(plan_text(("a", "extraction", "a-small", "Do a.", "cheap and fine")), sel, 8)
    assert plan[0].route == "a-small" and plan[0].reason == "cheap and fine"
    for bad in (
        plan_text(("a", "poetry", "a-small", "x", "y")),
        plan_text(("a", "extraction", "nobody", "x", "y")),
        plan_text(*[(f"s{i}", "extraction", "a-small", "x", "y") for i in range(9)]),
        "not json",
    ):
        with pytest.raises(PlanValidationError):
            parse_assignment(bad, sel, 8)


def test_assignment_rejects_demoted_route(two_family_roster):
    ledger = Ledger(Memory())
    for _ in range(3):
        ledger.record("a-small", "extraction", BAD)
    with pytest.raises(PlanValidationError, match="demoted"):
        parse_assignment(
            plan_text(("a", "extraction", "a-small", "x", "y")), RouteSelector(two_family_roster, ledger=ledger), 8
        )


def test_assignment_retries_once_then_fails_clearly(two_family_roster):
    replies = iter(["junk", plan_text(("a", "extraction", "a-small", "Do a.", "ok"))])
    rejected = []
    planner = AssignmentPlanner(
        lambda p: next(replies), RouteSelector(two_family_roster), on_rejected=lambda *a: rejected.append(a)
    )
    assert [s.id for s in planner.plan(GOAL)] == ["a"] and len(rejected) == 1
    with pytest.raises(PlanningError, match="2 attempts"):
        AssignmentPlanner(lambda p: "junk", RouteSelector(two_family_roster)).plan(GOAL)


def test_orchestrator_model_assigns_and_reasons_are_audited(two_family_roster):
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory).run(GOAL)
    assert result.plan_source == "orchestrator" and result.status == "completed"
    assert result.planning.route == "a-large"
    assigned = [e for e in memory.get_audit(result.run_id) if e.event == "assigned"]
    assert len(assigned) == len(result.subtasks)
    assert all(e.data["reason"] and e.data["assigned_by"] == "orchestrator" for e in assigned)


def test_orchestrator_invalid_plan_retry_and_stop(two_family_roster):
    ok = Orchestrator(two_family_roster, {"mock": MockProvider({"a-large": MockScenario(invalid_plan_times=1)})})
    assert ok.run(GOAL).status == "completed"
    bad = Orchestrator(two_family_roster, {"mock": MockProvider({"a-large": MockScenario(invalid_plan_times=5)})})
    result = bad.run(GOAL)
    assert result.status == "completed" and result.plan_source == "fallback"
    assert result.planning.status == "failed" and "fell back" in result.notes[-1]


def test_no_orchestrator_route_falls_back_to_roster_default():
    roster = make_roster(route("x", "a", 1, 1, 1, ["extraction", "reasoning"]))
    result = Orchestrator(roster, {"mock": MockProvider()}).run(GOAL)
    assert result.plan_source == "fallback" and "orchestrator" in result.notes[-1]
    assert [(s.subtask_id, s.route) for s in result.subtasks] == [("goal", "x")]


# Review, grading, escalation


def test_cross_family_review_and_good_grade(two_family_roster):
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory).run(simple_job(1))
    res = result.subtasks[0]
    assert res.route == "a-small" and res.reviewer.startswith("b-") and res.grades == {"a-small": GOOD}


def test_one_fix_round_grades_ok(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(wrong_answer_times=1)})
    res = Orchestrator(two_family_roster, {"mock": provider}).run(simple_job(1)).subtasks[0]
    assert res.status == "done" and res.grades == {"a-small": OK}


def test_bad_result_escalates_once_to_stronger_route(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(wrong_answer_when="Task number")})
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": provider}, memory=memory).run(simple_job(1))
    res = result.subtasks[0]
    assert res.escalated_from == "a-small" and res.route == "a-large"
    assert res.grades == {"a-small": BAD, "a-large": GOOD} and res.status == "done"
    assert any(e.event == "escalated" for e in memory.get_audit(result.run_id))


def test_repeated_bad_results_demote_route_for_that_task_type(two_family_roster):
    provider = MockProvider({"a-small": MockScenario(wrong_answer_when="Task number")})
    memory = Memory()
    orch = Orchestrator(two_family_roster, {"mock": provider}, memory=memory)
    demoted = []
    for _ in range(3):
        demoted += orch.run(simple_job(1)).demoted
    assert demoted == ["a-small/extraction"]
    assert orch.run(simple_job(1)).subtasks[0].route != "a-small"


def test_deterministic_check_runs_before_review(two_family_roster):
    from earnedroute.planner import Subtask

    job = Job(
        name="c",
        goal="",
        subtasks=(Subtask(id="s", prompt="Task number 1", task_type="extraction", checks=("never",)),),
    )
    orch = Orchestrator(
        two_family_roster,
        {"mock": MockProvider()},
        checks={"never": lambda out: "always fails"},
        escalation_enabled=False,
    )
    res = orch.run(job).subtasks[0]
    assert res.review_status == "check_failed" and res.reviewer is None and res.grades == {"a-small": BAD}


def test_no_other_family_is_reported_not_self_reviewed():
    roster = make_roster(route("x", "a", 1, 1, 1, ["extraction"]), route("y", "a", 2, 1, 1, ["review"]))
    res = Orchestrator(roster, {"mock": MockProvider()}).run(simple_job(1)).subtasks[0]
    assert res.status == "unreviewed" and res.review_status == "no_other_family" and res.grades == {}


def test_parse_verdict_ignores_self_claims():
    assert parse_verdict("VERDICT: PASS\nfine").passed
    assert not parse_verdict("I am sure my answer is correct. VERDICT: FAIL\nthe total is wrong").passed
