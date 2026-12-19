import sqlite3

from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.providers import MockProvider

from .conftest import simple_job


def test_audit_log_is_persisted_in_sqlite(tmp_path, two_family_roster):
    db = tmp_path / "runs.db"
    with Memory(db) as memory:
        orch = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory)
        result = orch.run(simple_job(2, chain=True), run_id="run-test-1")

    conn = sqlite3.connect(db)
    events = [
        row[0] for row in conn.execute("SELECT event FROM audit_log WHERE run_id = ? ORDER BY seq", ("run-test-1",))
    ]
    assert events[0] == "run_started" and events[-1] == "run_finished"
    for expected in ("approval", "routed", "attempt", "model_call", "review", "subtask_finished"):
        assert expected in events
    run = conn.execute("SELECT status, spent_usd, mode FROM runs WHERE run_id = 'run-test-1'").fetchone()
    assert run[0] == "completed" and run[2] == "mock"
    assert run[1] == result.spent_usd > 0
    rows = conn.execute(
        "SELECT subtask_id, status, route, reviewer FROM subtask_results "
        "WHERE run_id = 'run-test-1' ORDER BY subtask_id"
    ).fetchall()
    assert [r[0] for r in rows] == ["s0", "s1"]
    assert all(r[1] == "done" and r[2] and r[3] for r in rows)
    conn.close()


def test_audit_entries_roundtrip_and_stats(two_family_roster):
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory).run(simple_job(1))
    entries = memory.get_audit(result.run_id)
    assert [e.seq for e in entries] == sorted(e.seq for e in entries)
    calls = [e for e in entries if e.event == "model_call"]
    assert {c.data["purpose"] for c in calls} == {"produce", "review"}
    assert all(c.data["simulated"] for c in calls)
    assert sum(c.data["cost_usd"] for c in calls) == result.spent_usd
    from earnedroute.ledger import Ledger

    assert [(r.route, r.task_type, r.good) for r in Ledger(memory).rows()] == [("a-small", "extraction", 1)]
