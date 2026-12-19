"""Agent loop with the scripted mock: completion, limits, recovery, change detection, context guard."""

from __future__ import annotations

import pytest

from earnedroute.agent import (
    BUDGET_EXHAUSTED,
    COMPLETED,
    ERROR,
    ITERATION_LIMIT,
    STEP_LIMIT,
    TRUNCATED,
    AgentRunner,
    Brief,
    guard_context,
)
from earnedroute.approval import AgentPolicy, Policy
from earnedroute.budget import BudgetBreaker
from earnedroute.cli import main
from earnedroute.memory import Memory
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.providers.base import Message, ToolCall
from earnedroute.tools import build_toolset

from .conftest import make_roster, route

ROSTER = make_roster(route("weak", "alpha", 1, 0.2, 0.8), route("strong", "beta", 2, 3.0, 12.0))
WEAK, STRONG = ROSTER.get("weak"), ROSTER.get("strong")
BRIEF = Brief("Make add() return the sum.", context="calc.py has a bug.", done_criteria=("python3 check.py prints ok",))
CALC = "def add(a, b):\n    return a - b\n"
CHECK = "from calc import add\nprint('ok' if add(2, 3) == 5 else 'wrong')\n"
FIX = ("replace_in_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"})
RUN_CHECK = ("run_command", {"command": "python3 check.py"})


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "check.py").write_text(CHECK)
    return root


def runner(scripts, memory=None, policy=None, **scenario):
    scenarios = {name: MockScenario(agent_script=tuple(turns), **scenario) for name, turns in scripts.items()}
    provider = MockProvider(scenarios)
    audit = memory.audit if memory is not None else None
    return AgentRunner({"mock": provider}, policy=policy, audit=audit, sleep=lambda s: None), provider


def test_agent_completes_and_detects_changes(ws):
    memory = Memory()
    script = [
        tool_turn(("read_file", {"path": "calc.py"})),
        tool_turn(FIX),
        tool_turn(RUN_CHECK),
        final_turn("Fixed add(); check.py prints ok."),
    ]
    agent, _ = runner({"strong": script}, memory)
    breaker = BudgetBreaker(1.0, 50)
    result = agent.run([STRONG], BRIEF, build_toolset(ws), breaker, run_id="r1", subtask_id="s1")
    assert result.status == COMPLETED and result.completed
    assert "Fixed add()" in result.report
    assert result.steps == 4 and result.model_calls == 4 == breaker.iterations
    assert [c.name for c in result.tool_calls] == ["read_file", "replace_in_file", "run_command"]
    assert "ok" in result.tool_calls[2].result and all(c.ok for c in result.tool_calls)
    assert result.files_changed.modified == ("calc.py",) and not result.files_changed.added
    assert result.cost_usd > 0 and result.cost_usd == pytest.approx(breaker.spent_usd)
    assert result.input_tokens > 0 and result.route == "strong" and result.simulated
    events = [e.event for e in memory.get_audit("r1")]
    assert events.count("agent_tool_call") == 3 and events.count("model_call") == 4
    assert events[0] == "agent_started" and events[-1] == "agent_finished"
    assert all(e.subtask_id == "s1" for e in memory.get_audit("r1"))
    assert result.to_dict()["files_changed"]["modified"] == ["calc.py"]


def test_weak_route_wrong_edit_strong_route_right_edit(tmp_path):
    wrong = ("replace_in_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a * b"})
    scripts = {
        "weak": [tool_turn(wrong), final_turn("Fixed add().")],
        "strong": [tool_turn(FIX), tool_turn(RUN_CHECK), final_turn("Fixed add(), check prints ok.")],
    }
    agent, _ = runner(scripts)
    outputs = {}
    for r in (WEAK, STRONG):
        root = tmp_path / r.name
        root.mkdir()
        (root / "calc.py").write_text(CALC)
        (root / "check.py").write_text(CHECK)
        result = agent.run([r], BRIEF, build_toolset(root), BudgetBreaker(1.0))
        assert result.status == COMPLETED and result.files_changed.modified == ("calc.py",)
        outputs[r.name] = (root / "calc.py").read_text()
    # both report success; only the workspace shows which one is right (the reviewer's job in phase B)
    assert "a * b" in outputs["weak"] and "a + b" in outputs["strong"]


def test_tool_error_is_fed_back_and_agent_recovers(ws):
    bad = ("replace_in_file", {"path": "calc.py", "old_text": "return a-b", "new_text": "return a + b"})
    script = [
        tool_turn(bad, ("read_file", {"path": "../outside.txt"}), ("no_such_tool", {})),
        tool_turn(FIX),
        final_turn("Fixed after reading the error."),
    ]
    agent, provider = runner({"strong": script})
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == COMPLETED
    assert [c.ok for c in result.tool_calls] == [False, False, False, True]
    assert "not found" in result.tool_calls[0].result and "outside the workspace" in result.tool_calls[1].result
    second_request = provider.calls[1].messages
    errors = [m for m in second_request if m.role == "tool"]
    assert len(errors) == 3 and all(m.is_error and m.content.startswith("error:") for m in errors)
    assert "a + b" in (ws / "calc.py").read_text()


def test_malformed_tool_arguments_are_reported(ws):
    class BadArgs(MockProvider):
        def complete(self, request):
            response = super().complete(request)
            if response.tool_calls:
                call = ToolCall("x", "read_file", {}, error="tool arguments were not valid JSON")
                return type(response)(**{**response.__dict__, "tool_calls": (call,)})
            return response

    agent = AgentRunner(
        {
            "mock": BadArgs(
                {
                    "strong": MockScenario(
                        agent_script=(tool_turn(("read_file", {"path": "calc.py"})), final_turn("done"))
                    )
                }
            )
        }
    )
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == COMPLETED and "not valid JSON" in result.tool_calls[0].result


def test_step_limit(ws):
    script = [tool_turn(("list_dir", {}))] * 10
    agent, _ = runner({"strong": script}, policy=Policy(agent=AgentPolicy(max_steps=3)))
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == STEP_LIMIT and result.steps == 3 and len(result.tool_calls) == 3
    limited = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0), limits=AgentPolicy(max_steps=1))
    assert limited.status == STEP_LIMIT and limited.steps == 1


def test_stops_on_budget(ws):
    script = [tool_turn(("list_dir", {}))] * 30
    agent, _ = runner({"strong": script})
    breaker = BudgetBreaker(0.03)
    result = agent.run([STRONG], BRIEF, build_toolset(ws), breaker)
    assert result.status == BUDGET_EXHAUSTED and "budget exhausted" in result.error
    assert 0 < result.steps < 20 and breaker.spent_usd <= breaker.limit_usd
    assert result.cost_usd == pytest.approx(breaker.spent_usd)


def test_stops_on_shared_iteration_cap(ws):
    script = [tool_turn(("list_dir", {}))] * 30
    agent, _ = runner({"strong": script})
    breaker = BudgetBreaker(1.0, max_iterations=5)
    breaker.tick()  # another worker of the same run already used one call
    result = agent.run([STRONG], BRIEF, build_toolset(ws), breaker)
    assert result.status == ITERATION_LIMIT and result.model_calls == 4 and breaker.iterations == 5


def test_provider_failure_is_an_error_status(ws):
    agent, _ = runner({"strong": [final_turn("x")]}, error_times=99)
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == ERROR and result.error and result.model_calls >= 1


def test_failover_to_next_route_in_chain(ws):
    scenarios = {
        "weak": MockScenario(error_times=99, agent_script=(final_turn("weak"),)),
        "strong": MockScenario(agent_script=(tool_turn(("list_dir", {})), final_turn("strong done"))),
    }
    agent = AgentRunner({"mock": MockProvider(scenarios)}, sleep=lambda s: None)
    result = agent.run([WEAK, STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == COMPLETED and result.route == "strong" and "strong done" in result.report


def test_truncated_output_is_retried_once_with_a_higher_limit(ws):
    memory = Memory()
    agent, provider = runner({"strong": [final_turn("done")]}, memory, truncate_times=1)
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0), run_id="t1")
    assert result.status == COMPLETED and result.steps == 1 and result.model_calls == 2
    first = provider.calls[0].max_tokens
    assert provider.calls[1].max_tokens == min(2 * first, Policy().max_output_tokens) > first
    assert "output_truncated" in [e.event for e in memory.get_audit("t1")]
    agent, _ = runner({"strong": [final_turn("done")]}, truncate_below=10**6)
    cut = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert cut.status == TRUNCATED and cut.model_calls == 2


def test_context_guard_keeps_brief_and_recent_results():
    big = "x" * 5000
    call = ToolCall("c", "read_file", {"path": "a"})
    messages = [Message("user", "brief " + big)]
    for i in range(4):
        messages += [
            Message("assistant", "", tool_calls=(call,)),
            Message("tool", f"result {i} " + big, tool_call_id="c", name="read_file"),
        ]
    shortened = guard_context(messages, 12_000)
    assert shortened == 3
    assert messages[0].content == "brief " + big
    assert messages[-1].content == "result 3 " + big
    assert "shortened from" in messages[2].content and len(messages[2].content) < 500
    assert guard_context(messages, 12_000) == 0  # already under the limit


def test_context_guard_runs_inside_the_loop(ws):
    (ws / "big.txt").write_text("line\n" * 3000)
    script = [tool_turn(("read_file", {"path": "big.txt"}))] * 4 + [final_turn("read it")]
    agent, provider = runner({"strong": script}, policy=Policy(agent=AgentPolicy(context_chars=12_000)))
    result = agent.run([STRONG], BRIEF, build_toolset(ws), BudgetBreaker(1.0))
    assert result.status == COMPLETED and result.context_trims >= 1
    last = provider.calls[-1].messages
    assert last[0].content == BRIEF.render() and "shortened from" in last[2].content
    assert "shortened" not in last[-1].content


def test_cli_agent_mock(tmp_path, ws, capsys):
    db = str(tmp_path / "a.db")
    code = main(
        [
            "agent",
            "--workspace",
            str(ws),
            "--route",
            "mock-small-a",
            "--goal",
            "Look around",
            "--mock",
            "--db",
            db,
            "--run-id",
            "ag1",
            "--max-steps",
            "5",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0 and "[1] list_dir" in out and "Status: completed" in out and "Files modified: none" in out
    assert main(["audit", "ag1", "--db", db]) == 0
    trail = capsys.readouterr().out
    assert "agent_tool_call" in trail and "status: completed" in trail
    assert (
        main(
            [
                "agent",
                "--workspace",
                str(ws / "missing"),
                "--route",
                "mock-small-a",
                "--goal",
                "x",
                "--mock",
                "--db",
                db,
            ]
        )
        == 2
    )
    assert (
        main(
            [
                "agent",
                "--workspace",
                str(ws),
                "--route",
                "mock-small-a",
                "--goal",
                "x",
                "--mock",
                "--db",
                db,
                "--budget",
                "0",
            ]
        )
        == 4
    )
