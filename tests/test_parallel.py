"""Parallel subtasks: overlap, ordering, shared budget, dependency blocking, thread-safe records, isolation."""

from __future__ import annotations

import dataclasses
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from earnedroute.approval import (
    ApprovalGate,
    ParallelPolicy,
    Policy,
    PolicyError,
    ProposedAction,
    approve_all,
    load_policy,
)
from earnedroute.budget import BudgetBreaker, BudgetExceeded
from earnedroute.cli import format_run_summary
from earnedroute.ledger import Ledger
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, Subtask
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.resilience import RateLimiter

from .conftest import POLICY_YAML, simple_job

BASE = Policy(actions={"generate": "auto", "tool": "auto"})


def parallel(policy: Policy, n: int = 2) -> Policy:
    # These tests are about merging; the default mock reviewer passes without running a check.
    return dataclasses.replace(
        policy, parallel=ParallelPolicy(max_workers=n), review=dataclasses.replace(policy.review, require_receipt=False)
    )


def orch(roster, policy, memory=None, tools=None, scenarios=None, tmp_path=None, **kwargs):
    return Orchestrator(
        roster,
        {"mock": MockProvider(scenarios or {})},
        memory=memory or Memory(),
        policy=policy,
        approval=approve_all,
        sleep=lambda s: None,
        tools=tools,
        runs_dir=(tmp_path / "runs") if tmp_path is not None else "runs",
        **kwargs,
    )


def tool_job(ids, deps=None):
    deps = deps or {}
    return Job(
        name="tools",
        goal="",
        subtasks=tuple(
            Subtask(
                id=i,
                prompt=f"step {i}",
                task_type="extraction",
                action="tool",
                tool="t",
                depends_on=tuple(deps.get(i, ())),
            )
            for i in ids
        ),
    )


def test_policy_key_parses_and_defaults_to_one():
    assert load_policy(POLICY_YAML).parallel.max_workers == 1
    assert ParallelPolicy.from_dict({"max_workers": 4}).max_workers == 4
    with pytest.raises(PolicyError):
        ParallelPolicy.from_dict({"max_workers": 0})


def test_independent_subtasks_overlap_in_time(two_family_roster):
    # Both tool steps must be inside the barrier at once, or it breaks after the timeout.
    barrier = threading.Barrier(2, timeout=10)

    def tool(call):
        barrier.wait()
        return "ok"

    result = orch(two_family_roster, parallel(BASE), tools={"t": tool}).run(tool_job(["a", "b"]))
    assert [s.status for s in result.subtasks] == ["done", "done"]


def test_sequential_default_does_not_overlap(two_family_roster):
    active, peak, lock = [0], [0], threading.Lock()

    def tool(call):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        with lock:
            active[0] -= 1
        return "ok"

    orch(two_family_roster, BASE, tools={"t": tool}).run(tool_job(["a", "b", "c"]))
    assert peak[0] == 1


def test_results_keep_declared_order(two_family_roster):
    # c finishes first, a last; the result list and printed summary still follow the declaration.
    gates = {k: threading.Event() for k in "abc"}

    def tool(call):
        sid = call.subtask.id
        nxt = {"c": None, "b": "c", "a": "b"}[sid]
        if nxt:
            assert gates[nxt].wait(10)
        gates[sid].set()
        return f"out {sid}"

    result = orch(two_family_roster, parallel(BASE, 3), tools={"t": tool}).run(tool_job(["a", "b", "c"]))
    assert [s.subtask_id for s in result.subtasks] == ["a", "b", "c"]
    assert all(s.status == "done" for s in result.subtasks)
    summary = format_run_summary(result, "mock")
    assert summary.index("\na ") < summary.index("\nb ") < summary.index("\nc ")


def test_failed_dependency_blocks_dependants(two_family_roster):
    def tool(call):
        if call.subtask.id == "a":
            raise RuntimeError("boom")
        return "ok"

    job = tool_job(["a", "b", "c", "d"], deps={"b": ["a"], "c": ["b"]})
    result = orch(two_family_roster, parallel(BASE, 4), tools={"t": tool}).run(job)
    status = {s.subtask_id: s.status for s in result.subtasks}
    assert status == {"a": "failed", "b": "skipped", "c": "skipped", "d": "done"}
    assert "dependencies not satisfied: a" in result.get("b").error


def test_dependants_wait_for_their_dependency(two_family_roster):
    seen = []

    def tool(call):
        seen.append(call.subtask.id)
        return "ok"

    job = tool_job(["a", "b", "c"], deps={"c": ["a", "b"]})
    result = orch(two_family_roster, parallel(BASE, 3), tools={"t": tool}).run(job)
    assert result.status == "completed"
    assert seen[-1] == "c"


def test_shared_budget_stops_run_and_is_not_overspent(two_family_roster):
    job = simple_job(12, task_type="extraction")
    budget = 0.0015
    memory = Memory()
    result = orch(two_family_roster, parallel(BASE, 4), memory=memory).run(job, budget_usd=budget, run_id="b")
    assert result.stop_reason == "budget_exhausted"
    assert result.spent_usd <= budget  # every estimate here is an upper bound, so the cap holds exactly
    statuses = [s.status for s in result.subtasks]
    assert "not_run" in statuses
    assert any(e.event == "budget_tripped" for e in memory.get_audit("b"))


def test_breaker_reservations_stop_parallel_calls_from_passing_the_limit():
    breaker = BudgetBreaker(1.0)
    breaker.reserve_in_flight = True
    ready, go = threading.Barrier(2, timeout=5), threading.Event()
    outcome = {}

    def holder():
        breaker.check(0.7)
        ready.wait()
        go.wait(5)
        breaker.charge(0.6)

    t = threading.Thread(target=holder)
    t.start()
    ready.wait()
    with pytest.raises(BudgetExceeded):
        breaker.check(0.4)  # 0.7 is reserved by the other thread
    outcome["tripped"] = breaker.tripped
    go.set()
    t.join()
    assert breaker.spent_usd == pytest.approx(0.6)
    assert "reserved by calls in flight" in outcome["tripped"]


def test_concurrent_audit_and_ledger_writes_lose_nothing():
    memory = Memory()  # in memory: a file database adds an fsync per commit and only slows the test
    ledger = Ledger(memory)
    memory.start_run("s", "stress", 1.0, "mock")
    threads, per = 16, 50

    def work(n):
        for i in range(per):
            memory.audit("s", "tick", f"t{n}", i=i)
            ledger.record("route", "extraction", "good", run_id="s", subtask_id=f"t{n}-{i}")
            memory.record_subtask("s", {"subtask_id": f"t{n}-{i}", "task_type": "extraction", "status": "done"})
            memory.bump_counter("stress")

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(work, range(threads)))
    assert len([e for e in memory.get_audit("s") if e.event == "tick"]) == threads * per
    assert len(ledger.rows()) >= 1 and sum(r.total for r in ledger.rows()) == threads * per
    assert len(memory.get_subtasks("s")) == threads * per
    assert memory.bump_counter("stress") == threads * per + 1
    memory.close()


def test_rate_limiter_spaces_concurrent_callers():
    now = [0.0]
    limiter = RateLimiter(1.0, clock=lambda: now[0], sleep=lambda s: None)
    with ThreadPoolExecutor(8) as pool:
        waits = sorted(pool.map(lambda _: limiter.acquire(), range(8)))
    assert waits == [float(i) for i in range(8)]


def test_approval_prompts_are_never_concurrent():
    active, peak, lock = [0], [0], threading.Lock()
    barrier = threading.Barrier(4, timeout=5)

    def ask(action):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        threading.Event().wait(0.01)
        with lock:
            active[0] -= 1
        return approve_all(action)

    gate = ApprovalGate(Policy(actions={"send": "needs_approval"}), ask)

    def review(n):
        barrier.wait()
        return gate.review(ProposedAction("send", f"s{n}", {"prompt": "x"})).allowed

    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(review, range(4)))
    assert peak[0] == 1


# isolated working copies


def write_script(path, text):
    return (tool_turn(("write_file", {"path": path, "content": text})), final_turn(f"Wrote {path}."))


def workspace_job(a_route, b_route, deps=()):
    return Job(
        name="ws",
        goal="",
        subtasks=(
            Subtask(id="a", prompt="Write the first file.", task_type="coding", route=a_route, mode="agent"),
            Subtask(
                id="b",
                prompt="Write the second file.",
                task_type="coding",
                route=b_route,
                mode="agent",
                depends_on=tuple(deps),
            ),
        ),
    )


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "base.txt").write_text("base\n")
    return root


def test_parallel_agents_editing_different_files_both_land(two_family_roster, ws, tmp_path):
    scenarios = {
        "a-small": MockScenario(agent_script=write_script("one.txt", "one\n")),
        "a-large": MockScenario(agent_script=write_script("two.txt", "two\n")),
    }
    memory = Memory()
    o = orch(
        two_family_roster, parallel(load_policy(POLICY_YAML)), memory=memory, scenarios=scenarios, tmp_path=tmp_path
    )
    result = o.run(workspace_job("a-small", "a-large"), workspace=ws, run_id="p1")
    assert [s.status for s in result.subtasks] == ["done", "done"], [s.error for s in result.subtasks]
    work = tmp_path / "runs" / "p1" / "workspace"
    assert (work / "one.txt").read_text() == "one\n"
    assert (work / "two.txt").read_text() == "two\n"
    assert not (ws / "one.txt").exists()
    events = [e.event for e in memory.get_audit("p1")]
    assert events.count("isolated_copy") == 2 and events.count("isolated_copy_merged") == 2


def test_same_file_conflict_is_reported_and_first_kept(two_family_roster, ws, tmp_path):
    scenarios = {
        "a-small": MockScenario(agent_script=write_script("same.txt", "from a\n")),
        "a-large": MockScenario(agent_script=write_script("same.txt", "from b\n")),
    }
    memory = Memory()
    o = orch(
        two_family_roster, parallel(load_policy(POLICY_YAML)), memory=memory, scenarios=scenarios, tmp_path=tmp_path
    )
    result = o.run(workspace_job("a-small", "a-large"), workspace=ws, run_id="p2")
    by_status = {s.status: s for s in result.subtasks}
    assert set(by_status) == {"done", "conflict"}
    loser = by_status["conflict"]
    assert "merge conflict: same.txt" in loser.error
    winner_text = "from a\n" if by_status["done"].subtask_id == "a" else "from b\n"
    assert (tmp_path / "runs" / "p2" / "workspace" / "same.txt").read_text() == winner_text
    conflicts = [e for e in memory.get_audit("p2") if e.event == "merge_conflict"]
    assert len(conflicts) == 1 and conflicts[0].subtask_id == loser.subtask_id
    assert result.status == "partial"


def test_dependent_workspace_subtasks_stay_sequential(two_family_roster, ws, tmp_path):
    scenarios = {
        "a-small": MockScenario(agent_script=write_script("same.txt", "from a\n")),
        "a-large": MockScenario(agent_script=write_script("same.txt", "from b\n")),
    }
    o = orch(two_family_roster, parallel(load_policy(POLICY_YAML)), scenarios=scenarios, tmp_path=tmp_path)
    result = o.run(workspace_job("a-small", "a-large", deps=["a"]), workspace=ws, run_id="p3")
    assert [s.status for s in result.subtasks] == ["done", "done"]
    assert (tmp_path / "runs" / "p3" / "workspace" / "same.txt").read_text() == "from b\n"
