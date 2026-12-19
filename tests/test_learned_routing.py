"""Learned routing: difficulty estimate, per-bucket decision rule, migration, probes and feedback."""

import sqlite3

import pytest

from earnedroute import cli
from earnedroute.approval import Policy, PolicyError, RoutingPolicy
from earnedroute.difficulty import COMPLEX, MEDIUM, SIMPLE, estimate
from earnedroute.learning import JUST_RIGHT, TOO_STRONG, TOO_WEAK, Learner, wilson_lower
from earnedroute.ledger import BAD, GOOD, Ledger
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import roster_lines
from earnedroute.providers import MockProvider
from earnedroute.selection import RouteSelector

from .conftest import simple_job

ALLOW = {"generate": "auto", "tool": "auto"}


def never(route):
    return False


def always(route):
    return True


# Difficulty estimate


def test_difficulty_simple_with_signals():
    d = estimate("Extract the delivery dates from the table.", "extraction")
    assert d.bucket == SIMPLE and d.score == 0
    assert d.signals == ("routine words extract: -1",)


def test_difficulty_medium_and_complex():
    medium = estimate(
        "Explain the trade-off between the two supplier offers.",
        "reasoning",
        done_criteria=("names both offers", "gives a recommendation"),
    )
    assert medium.bucket == MEDIUM and medium.score == 3
    assert "task type reasoning: +1" in medium.signals and "2 done criteria: +1" in medium.signals
    complex_ = estimate(
        "Refactor the parser and debug the failing case. " * 40,
        "coding",
        done_criteria=("a", "b", "c", "d"),
        depends_on=("x", "y"),
        agent=True,
    )
    assert complex_.bucket == COMPLEX
    assert complex_.score == 2 + 2 + 1 + 1 + 1 + 2
    assert estimate("Refactor it", "coding") == estimate("Refactor it", "coding")  # deterministic


def test_difficulty_is_recorded_in_audit_and_outcomes(two_family_roster):
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory).run(simple_job(1))
    assigned = [e for e in memory.get_audit(result.run_id) if e.event == "assigned"][0]
    assert assigned.data["difficulty"] == SIMPLE and assigned.data["difficulty_signals"]
    assert result.subtasks[0].difficulty == SIMPLE
    assert memory.bucket_counts("extraction", SIMPLE) == {"a-small": {GOOD: 1}}


# Decision rule


def test_wilson_lower_bound():
    assert wilson_lower(0, 0) == 0.0
    assert wilson_lower(8, 8) == pytest.approx(0.747, abs=0.001)
    assert wilson_lower(5, 5) < 0.7 < wilson_lower(10, 10)


def _learner(memory, **kw):
    return Learner(memory, RoutingPolicy(learned=True, **kw))


def test_learned_picks_cheaper_route_with_enough_evidence(two_family_roster):
    memory = Memory()
    ledger = Ledger(memory)
    for _ in range(10):
        ledger.record("a-small", "reasoning", GOOD, difficulty=MEDIUM)
    sel = RouteSelector(two_family_roster, ledger=ledger)
    decision = _learner(memory).decide(sel, "reasoning", MEDIUM, never)
    assert decision.route.name == "a-small" and decision.source == "learned"
    assert "10/10" in decision.reason and "b-large" in decision.reason
    # other bucket: no evidence there, roster default stays
    other = _learner(memory).decide(sel, "reasoning", COMPLEX, never)
    assert other.route.name == "b-large" and other.source == "roster_default"
    assert "not enough evidence" in other.reason


def test_not_enough_evidence_falls_back_to_roster_default(two_family_roster):
    memory = Memory()
    ledger = Ledger(memory)
    for _ in range(5):
        ledger.record("a-small", "reasoning", GOOD, difficulty=MEDIUM)
    sel = RouteSelector(two_family_roster, ledger=ledger)
    decision = _learner(memory).decide(sel, "reasoning", MEDIUM, never)
    assert decision.route.name == "b-large" and decision.source == "roster_default"
    assert "a-small 5/5 ok" in decision.reason and "need 8 outcomes" in decision.reason
    # learned off: same evidence is ignored and the reason is the old one
    off = Learner(memory).decide(sel, "reasoning", MEDIUM, never)
    assert off.route.name == "b-large" and off.reason == "roster default for reasoning (fallback, tier 2)"


def test_poor_roster_default_gives_way_to_stronger_route_with_evidence(two_family_roster):
    memory = Memory()
    ledger = Ledger(memory)
    for grade in (GOOD, BAD) * 5:
        ledger.record("b-large", "reasoning", grade, difficulty=COMPLEX)
    for _ in range(9):
        ledger.record("a-large", "reasoning", GOOD, difficulty=COMPLEX)
    sel = RouteSelector(two_family_roster, ledger=ledger)
    assert not ledger.is_demoted("b-large", "reasoning")
    decision = _learner(memory).decide(sel, "reasoning", COMPLEX, never)
    assert decision.route.name == "a-large" and decision.source == "learned"


def test_pin_wins_over_learned_choice_and_probes(two_family_roster):
    memory = Memory()
    ledger = Ledger(memory)
    for _ in range(10):
        ledger.record("a-small", "reasoning", GOOD, difficulty=MEDIUM)
    sel = RouteSelector(two_family_roster, ledger=ledger, pins={"reasoning": "a-large"})
    decision = _learner(memory, probe_every=1).decide(sel, "reasoning", MEDIUM, always)
    assert decision.route.name == "a-large" and decision.source == "pin" and not decision.probe


def test_policy_routing_block():
    assert Policy.from_dict({}).routing == RoutingPolicy()
    routing = Policy.from_dict(
        {"routing": {"learned": True, "probe_every": 3, "min_samples": 4, "min_success_bound": 0.6}}
    ).routing
    assert routing == RoutingPolicy(True, 4, 0.6, 3)
    for bad in ({"learned": "yes"}, {"probe_every": -1}, {"min_success_bound": 1.5}, {"min_samples": 0}):
        with pytest.raises(PolicyError):
            Policy.from_dict({"routing": bad})


def test_orchestrator_sees_bucket_evidence_only_when_learned(two_family_roster):
    memory = Memory()
    Ledger(memory).record("a-small", "extraction", GOOD, difficulty=SIMPLE)
    orch = Orchestrator(
        two_family_roster,
        {"mock": MockProvider()},
        memory=memory,
        policy=Policy(actions=ALLOW, routing=RoutingPolicy(learned=True)),
    )
    text = "\n".join(roster_lines(orch.selector))
    assert "successes/outcomes by task type/difficulty: extraction/simple 1/1" in text
    plain = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory)
    assert "successes/outcomes" not in "\n".join(roster_lines(plain.selector))


# Migration


def test_old_database_is_migrated(tmp_path):
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE route_outcomes (seq INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL, "
        "task_type TEXT NOT NULL, grade TEXT NOT NULL, run_id TEXT, subtask_id TEXT, ts REAL NOT NULL)"
    )
    for _ in range(3):
        conn.execute("INSERT INTO route_outcomes (route, task_type, grade, ts) VALUES ('a-small', 'coding', 'bad', 1)")
    conn.commit()
    conn.close()
    with Memory(path) as memory:
        ledger = Ledger(memory)
        assert ledger.is_demoted("a-small", "coding")  # old rows still drive the ledger
        assert memory.all_bucket_counts() == []  # but belong to no bucket
        ledger.record("a-small", "coding", GOOD, difficulty=MEDIUM)
        assert memory.bucket_counts("coding", MEDIUM) == {"a-small": {GOOD: 1}}
    with Memory(path) as memory:  # opening twice is harmless
        assert len(memory.recent_outcomes("a-small", "coding", 10)) == 4


# Probes


def _demote(memory, route="a-small", task_type="extraction"):
    for _ in range(3):
        Ledger(memory).record(route, task_type, BAD)


def test_demoted_route_recovers_through_probes(two_family_roster):
    memory = Memory()
    _demote(memory)
    orch = Orchestrator(
        two_family_roster,
        {"mock": MockProvider()},
        memory=memory,
        policy=Policy(actions=ALLOW, routing=RoutingPolicy(probe_every=2)),
    )
    routes, probes = [], []
    for _ in range(5):
        result = orch.run(simple_job(1))
        routes.append(result.subtasks[0].route)
        probes.append(result.probes)
    assert routes == ["b-small", "a-small", "b-small", "a-small", "a-small"]
    assert probes == [[], ["s0/a-small"], [], ["s0/a-small"], []]
    assert not orch.ledger.is_demoted("a-small", "extraction")
    assert memory.conn.execute("SELECT value FROM routing_counters").fetchone()[0] == 4
    audit = memory.get_audit(result.run_id)
    assert [e.data["assigned_by"] for e in audit if e.event == "assigned"] == ["roster_default"]


def test_probe_marked_in_audit_and_summary(two_family_roster):
    memory = Memory()
    _demote(memory)
    orch = Orchestrator(
        two_family_roster,
        {"mock": MockProvider()},
        memory=memory,
        policy=Policy(actions=ALLOW, routing=RoutingPolicy(probe_every=1)),
    )
    result = orch.run(simple_job(1))
    res = result.subtasks[0]
    assert res.probe == "a-small" and res.assigned_by == "probe" and res.reviewer
    events = memory.get_audit(result.run_id)
    assert any(e.event == "assigned" and e.data.get("probe") for e in events)
    assert any(e.event == "ledger_outcome" and e.data.get("probe") for e in events)
    assert "probe assignment (graded like any outcome): s0/a-small" in cli.format_run_summary(result, "mock")


def test_no_probe_without_review(two_family_roster):
    memory = Memory()
    _demote(memory)
    orch = Orchestrator(
        two_family_roster,
        {"mock": MockProvider()},
        memory=memory,
        review_enabled=False,
        policy=Policy(actions=ALLOW, routing=RoutingPolicy(probe_every=1)),
    )
    assert orch.run(simple_job(1)).subtasks[0].route == "b-small"
    assert memory.conn.execute("SELECT COUNT(*) FROM routing_counters").fetchone()[0] == 0


# Feedback


def _run(db, roster, task_type="extraction", routing=None):
    with Memory(db) as memory:
        orch = Orchestrator(
            roster,
            {"mock": MockProvider()},
            memory=memory,
            policy=Policy(actions=ALLOW, routing=routing or RoutingPolicy()),
        )
        return orch.run(simple_job(1, task_type=task_type))


@pytest.mark.parametrize("label, successes, failures", [(TOO_WEAK, 1, 1), (JUST_RIGHT, 2, 0)])
def test_feedback_counts_as_evidence_and_can_be_removed(
    tmp_path, capsys, two_family_roster, label, successes, failures
):
    db = str(tmp_path / "m.sqlite")
    result = _run(db, two_family_roster)
    assert cli.main(["feedback", result.run_id, "s0", label, "--note", "checked by hand", "--db", db]) == 0
    assert f"{label} for a-small on extraction/simple" in capsys.readouterr().out
    with Memory(db) as memory:
        ev = Learner(memory).evidence("extraction", SIMPLE)["a-small"]
        assert (ev.successes, ev.failures, ev.from_feedback) == (successes, failures, 1)
        assert memory.bucket_counts("extraction", SIMPLE) == {"a-small": {GOOD: 1}}  # outcomes untouched
        fid = memory.feedback()[0]["feedback_id"]
    assert cli.main(["feedback", "--list", "--db", db]) == 0
    listing = capsys.readouterr().out
    assert label in listing and "checked by hand" in listing
    assert cli.main(["feedback", "--remove", str(fid), "--db", db]) == 0
    with Memory(db) as memory:
        ev = Learner(memory).evidence("extraction", SIMPLE)["a-small"]
        assert (ev.successes, ev.failures) == (1, 0) and memory.feedback() == []


def test_feedback_too_strong_tries_one_step_cheaper_once(tmp_path, capsys, two_family_roster):
    db = str(tmp_path / "m.sqlite")
    learned = RoutingPolicy(learned=True)
    first = _run(db, two_family_roster, "reasoning", learned)
    assert first.subtasks[0].route == "b-large"
    assert cli.main(["feedback", first.run_id, "s0", TOO_STRONG, "--db", db]) == 0
    second = _run(db, two_family_roster, "reasoning", learned)
    res = second.subtasks[0]
    assert res.route == "b-small" and res.probe == "b-small" and "too-strong" in res.reason
    third = _run(db, two_family_roster, "reasoning", learned)
    assert third.subtasks[0].route == "b-large" and not third.probes  # one probe per label
    # Removing the label removes the preference; with learned off it never applies.
    assert cli.main(["feedback", "--remove", "1", "--db", db]) == 0
    with Memory(db) as memory:
        assert memory.feedback() == []
    capsys.readouterr()


def test_feedback_rejects_bad_input(tmp_path, capsys, two_family_roster):
    db = str(tmp_path / "m.sqlite")
    result = _run(db, two_family_roster)
    assert cli.main(["feedback", result.run_id, "s0", "too-cheap", "--db", db]) == 2
    assert cli.main(["feedback", result.run_id, "nope", "too-weak", "--db", db]) == 2
    assert cli.main(["feedback", "--db", db]) == 2
    assert cli.main(["feedback", "--remove", "99", "--db", db]) == 2
    capsys.readouterr()
