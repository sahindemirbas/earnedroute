"""Check receipts, check outcome states, the pre-check and `earnedroute resume`."""

from __future__ import annotations

import dataclasses
import shutil
import sqlite3
import stat

import pytest

from earnedroute.approval import load_policy
from earnedroute.cli import main
from earnedroute.memory import Memory
from earnedroute.planner import Job, Subtask
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.providers.mock import verdict_turn
from earnedroute.receipts import ReceiptStore, criterion_command, tree_hash
from earnedroute.resume import ResumeRefused

from .conftest import POLICY_YAML, make_roster, route
from .test_workspace_jobs import CALC, CHECK, CHECKING_REVIEW, GOOD_FIX, RUN_CHECK, WRONG_FIX, orchestrator

POLICY = load_policy(POLICY_YAML)
PRECHECK_POLICY = dataclasses.replace(POLICY, precheck=True)
CRITERION = "`python3 check.py` exits 0"
WORKER = MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed add().")))


def scenarios(review=CHECKING_REVIEW, worker=WORKER):
    return {
        "a-small": worker,
        "b-small": MockScenario(review_script=review),
        "b-large": MockScenario(review_script=review),
    }


def job(n=1, criteria=(CRITERION,)):
    subtasks = tuple(
        Subtask(
            f"s{i}",
            f"Make check.py pass (step {i}).",
            "coding",
            done_criteria=criteria,
            depends_on=(f"s{i - 1}",) if i else (),
        )
        for i in range(n)
    )
    return Job(name="ws-job", goal="fix calc", subtasks=subtasks)


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "check.py").write_text(CHECK)
    return root


def provider_of(orch) -> MockProvider:
    return orch.providers["mock"]


def test_tree_hash_ignores_skipped_folders_and_tracks_content(tmp_path):
    (tmp_path / "a.txt").write_text("one")
    first = tree_hash(tmp_path)
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"x")
    assert tree_hash(tmp_path) == first
    (tmp_path / "a.txt").write_text("two")
    assert tree_hash(tmp_path) != first


def test_criterion_command_parsing():
    assert criterion_command("`python3 check.py` exits 0") == "python3 check.py"
    assert criterion_command("pytest -q exits 0") == "pytest -q"
    assert criterion_command("The README mentions the fix") is None


def test_receipt_per_check_with_tree_hash_then_valid_stale_tampered(two_family_roster, ws, tmp_path):
    db = str(tmp_path / "r.db")
    with Memory(db) as memory:
        orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path)
        result = orch.run(job(), workspace=ws, run_id="r1")
        assert result.status == "completed" and result.evidence == "current"
        res = result.subtasks[0]
        assert [c["state"] for c in res.checks] == ["passed"]
        assert res.checks[0]["command"] == "python3 check.py"
        assert res.checks[0]["tree_hash"] == tree_hash(result.workspace)
        store = ReceiptStore(memory)
        assert [r["status"] for r in store.verify("r1", result.workspace)] == ["valid"]
        assert any(e.event == "check_receipt" for e in memory.get_audit("r1"))

    key = tmp_path / "r.db.receipts-key"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert main(["receipts", "r1", "--db", db, "--verify"]) == 0

    (tmp_path / "runs" / "r1" / "workspace" / "calc.py").write_text("changed\n")
    with Memory(db) as memory:
        assert [r["status"] for r in ReceiptStore(memory).verify("r1", result.workspace)] == ["stale"]
    assert main(["receipts", "r1", "--db", db, "--verify"]) == 3

    conn = sqlite3.connect(db)
    conn.execute("UPDATE check_receipts SET exit_code = 1 WHERE run_id = 'r1'")
    conn.commit()
    conn.close()
    with Memory(db) as memory:
        report = ReceiptStore(memory).verify("r1")
    assert report[0]["status"] == "tampered" and "receipt hash" in report[0]["reason"]
    assert main(["receipts", "r1", "--db", db, "--verify"]) == 4


def test_broken_chain_is_tampered(tmp_path):
    with Memory(str(tmp_path / "c.db")) as memory:
        store = ReceiptStore(memory)
        for i in range(3):
            store.add(
                "rx",
                subtask_id="s",
                kind="review_command",
                command=f"cmd {i}",
                state="passed",
                exit_code=0,
                reason="",
                output="ok",
                started_at=1.0,
                finished_at=2.0,
                route="b-small",
                tree=None,
            )
        assert {r["status"] for r in store.verify("rx")} == {"valid"}
        memory.conn.execute("DELETE FROM check_receipts WHERE run_id = 'rx' AND seq = 2")
        memory.conn.commit()
        report = store.verify("rx")
    assert [r["status"] for r in report] == ["valid", "tampered"]
    assert "chain" in report[1]["reason"]


def test_failed_check_grades_the_route(two_family_roster, ws, tmp_path):
    worker = MockScenario(agent_script=(tool_turn(WRONG_FIX), final_turn("Changed it.")))
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(worker=worker), memory, tmp_path)
    orch.escalation_enabled = False
    result = orch.run(job(), workspace=ws, run_id="r1")
    res = result.subtasks[0]
    assert res.checks[-1]["state"] == "failed" and res.checks[-1]["exit_code"] == 1
    assert res.grades == {"a-small": "bad"}


@pytest.mark.parametrize(
    "command, state",
    [
        ({"command": "curl https://example.com"}, "blocked"),
        ({"command": 'python3 -c "import time; time.sleep(5)"', "timeout_s": 0.3}, "not_executed"),
    ],
)
def test_checks_that_could_not_run_leave_the_ledger_untouched(two_family_roster, ws, tmp_path, command, state):
    review = (tool_turn(("run_command", command)), verdict_turn())
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(review=review), memory, tmp_path)
    result = orch.run(job(), workspace=ws, run_id="r1")
    res = result.subtasks[0]
    assert [c["state"] for c in res.checks] == [state]
    assert res.checks[0]["reason"]
    assert res.review_status == state and res.status == "unreviewed"
    assert res.grades == {} and memory.outcome_counts() == []
    assert any(e.event == "review_skipped" and e.data.get("check_state") == state for e in memory.get_audit("r1"))


def test_precheck_skips_the_worker_when_the_check_already_passes(two_family_roster, ws, tmp_path):
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path, policy=PRECHECK_POLICY)
    result = orch.run(job(), workspace=ws, run_id="r1")
    res = result.subtasks[0]
    assert result.status == "completed" and res.status == "precheck_passed"
    assert provider_of(orch).calls == [] and result.spent_usd == 0 and res.cost_usd == 0
    assert memory.outcome_counts() == []
    assert [(c["kind"], c["state"]) for c in res.checks] == [("precheck", "passed")]


def test_precheck_blocked_reports_and_runs_the_worker(two_family_roster, ws, tmp_path):
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path, policy=PRECHECK_POLICY)
    result = orch.run(job(criteria=("`make check` exits 0",)), workspace=ws, run_id="r1")
    res = result.subtasks[0]
    assert res.checks[0]["kind"] == "precheck" and res.checks[0]["state"] == "blocked"
    assert provider_of(orch).calls  # the worker ran
    assert any(e.event == "precheck" and e.data["states"] == ["blocked"] for e in memory.get_audit("r1"))


def test_precheck_off_by_default(two_family_roster, ws, tmp_path):
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    orch = orchestrator(two_family_roster, scenarios(), Memory(), tmp_path)
    result = orch.run(job(), workspace=ws, run_id="r1")
    assert result.subtasks[0].status == "done" and provider_of(orch).calls


def _stopped_run(roster, ws, tmp_path, memory):
    """Two chained subtasks with a budget that runs out during the second one."""
    probe = orchestrator(roster, scenarios(), Memory(), tmp_path / "probe")
    full = probe.run(job(2), workspace=ws, run_id="probe")
    first_cost = full.get("s0").cost_usd
    # Calls are admitted on a pre-call estimate, so find the smallest budget that lets s0 finish.
    for i, factor in enumerate((1.5, 2, 3, 5, 8, 13, 21, 34, 55)):
        trial = orchestrator(roster, scenarios(), Memory(), tmp_path / "probe").run(
            job(2), workspace=ws, run_id=f"t{i}", budget_usd=first_cost * factor
        )
        if trial.get("s0").status == "done":
            break
    orch = orchestrator(roster, scenarios(), memory, tmp_path)
    result = orch.run(job(2), workspace=ws, run_id="r1", budget_usd=first_cost * factor)
    assert result.stop_reason == "budget_exhausted"
    assert result.get("s0").status == "done" and result.get("s1").status == "interrupted"
    return result


def test_resume_after_budget_stop_finishes_without_rerunning_done_subtasks(two_family_roster, ws, tmp_path):
    memory = Memory()
    stopped = _stopped_run(two_family_roster, ws, tmp_path, memory)
    orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path)
    result = orch.resume("r1", budget_usd=1.0)
    assert result.status == "completed" and result.resumed and result.run_id == "r1"
    calls = provider_of(orch).calls
    assert len(calls) == 5  # s1 only: two worker turns and three reviewer turns
    assert result.spent_usd > stopped.spent_usd and result.budget_usd == pytest.approx(stopped.budget_usd + 1.0)
    assert result.get("s0").cost_usd == stopped.get("s0").cost_usd
    events = [e.event for e in memory.get_audit("r1")]
    assert events.count("run_resumed") == 1 and "subtask_reloaded" in events
    assert memory.get_run("r1")["status"] == "completed"


def test_resume_guards(two_family_roster, ws, tmp_path):
    memory = Memory()
    stopped = _stopped_run(two_family_roster, ws, tmp_path, memory)
    other = make_roster(
        *[
            route(n, f, t, 0.2, 0.8, d)
            for n, f, t, d in (
                ("a-small", "alpha", 1, ["coding"]),
                ("b-small", "beta", 1, ["review"]),
                ("b-large", "beta", 2, ["review"]),
            )
        ]
    )
    with pytest.raises(ResumeRefused, match="roster changed"):
        orchestrator(other, scenarios(), memory, tmp_path).resume("r1")
    with pytest.raises(ResumeRefused, match="policy changed"):
        orchestrator(two_family_roster, scenarios(), memory, tmp_path, policy=PRECHECK_POLICY).resume("r1")

    calc = tmp_path / "runs" / "r1" / "workspace" / "calc.py"
    calc.write_text(calc.read_text() + "# edited\n")
    with pytest.raises(ResumeRefused, match="accept-workspace-changes"):
        orchestrator(two_family_roster, scenarios(), memory, tmp_path).resume("r1", budget_usd=1.0)
    result = orchestrator(two_family_roster, scenarios(), memory, tmp_path).resume(
        "r1", budget_usd=1.0, accept_workspace_changes=True
    )
    assert result.status == "completed" and any("changed since the run stopped" in n for n in result.notes)

    with pytest.raises(ResumeRefused, match="completed"):
        orchestrator(two_family_roster, scenarios(), memory, tmp_path).resume("r1")
    with pytest.raises(ResumeRefused, match="not found"):
        orchestrator(two_family_roster, scenarios(), memory, tmp_path).resume("nope")
    assert stopped.workspace is not None


def test_resume_refuses_when_the_working_copy_is_gone(two_family_roster, ws, tmp_path):
    memory = Memory()
    _stopped_run(two_family_roster, ws, tmp_path, memory)
    shutil.rmtree(tmp_path / "runs" / "r1" / "workspace")
    with pytest.raises(ResumeRefused, match="is gone"):
        orchestrator(two_family_roster, scenarios(), memory, tmp_path).resume("r1", budget_usd=1.0)


def test_resume_with_allowed_config_change(two_family_roster, ws, tmp_path):
    memory = Memory()
    _stopped_run(two_family_roster, ws, tmp_path, memory)
    orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path, policy=PRECHECK_POLICY)
    result = orch.resume("r1", budget_usd=1.0, allow_config_change=True)
    assert result.status == "completed" and any("changed policy" in n for n in result.notes)


def test_stale_evidence_is_reported_in_the_run_result(two_family_roster, ws, tmp_path):
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(), memory, tmp_path)
    original = orch._after_run

    def edit_then_finish(result):
        (tmp_path / "runs" / "r1" / "workspace" / "calc.py").write_text("late edit\n")
        original(result)

    orch._after_run = edit_then_finish
    result = orch.run(job(), workspace=ws, run_id="r1")
    assert result.evidence == "stale"
    assert any("the final files were not checked" in n for n in result.notes)


def test_old_database_opens_and_gains_the_new_tables(tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE runs (run_id TEXT PRIMARY KEY, job_name TEXT, mode TEXT, status TEXT, "
        "stop_reason TEXT, budget_usd REAL, spent_usd REAL, iterations INTEGER, started_at REAL, "
        "finished_at REAL);"
        "INSERT INTO runs VALUES ('old', 'j', 'mock', 'partial', 'budget_exhausted', 1, 1, 3, 0, 1);"
    )
    conn.close()
    with Memory(db) as memory:
        assert ReceiptStore(memory).for_run("old") == []
        orch = orchestrator(make_roster(route("a-small", "alpha", 1, 0.2, 0.8, ["coding"])), {}, memory, tmp_path)
        with pytest.raises(ResumeRefused, match="no stored state"):
            orch.resume("old")
    assert main(["receipts", "old", "--db", db]) == 0


def test_receipts_listing_cli(two_family_roster, ws, tmp_path, capsys):
    db = str(tmp_path / "r.db")
    with Memory(db) as memory:
        orchestrator(two_family_roster, scenarios(), memory, tmp_path).run(job(), workspace=ws, run_id="r1")
    capsys.readouterr()
    assert main(["receipts", "r1", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "1 check receipt(s)" in out and "python3 check.py" in out and "passed" in out
    assert "receipts-key" not in out
    assert RUN_CHECK[1]["command"] in out
