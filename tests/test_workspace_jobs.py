"""Workspace jobs: agent workers, the verifying reviewer agent, working copies, grading and limits."""

from __future__ import annotations

import dataclasses
import json

import pytest

from earnedroute.approval import AgentPolicy, approve_all, load_policy
from earnedroute.cli import main
from earnedroute.ledger import Ledger
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, Subtask, load_job
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.providers.mock import verdict_turn
from earnedroute.review import parse_agent_verdict

from .conftest import POLICY_YAML

CALC = "def add(a, b):\n    return a - b\n"
CHECK = "import sys\nfrom calc import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n"
RUN_CHECK = ("run_command", {"command": "python3 check.py"})
GOOD_FIX = ("replace_in_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return a + b"})
WRONG_FIX = ("replace_in_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return b - a"})
WRONG_AGAIN = ("replace_in_file", {"path": "calc.py", "old_text": "return b - a", "new_text": "return a * b"})
STRONG_FIX = ("write_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"})
CHECKING_REVIEW = (tool_turn(("read_file", {"path": "calc.py"})), tool_turn(RUN_CHECK), verdict_turn())
GOAL = "Make add() in calc.py return the sum so that python3 check.py exits 0."
POLICY = load_policy(POLICY_YAML)


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "check.py").write_text(CHECK)
    return root


def orchestrator(roster, scenarios, memory, tmp_path, policy=POLICY, events=None):
    provider = MockProvider({k: v for k, v in scenarios.items()})
    return Orchestrator(roster, {"mock": provider}, memory=memory, policy=policy, approval=approve_all,
                        sleep=lambda s: None, runs_dir=tmp_path / "runs",
                        on_event=(lambda kind, data: events.append((kind, data))) if events is not None else None)


def goal_job(**kwargs):
    return Job(name="ws-job", goal=GOAL, task_type="coding", **kwargs)


def run(roster, scenarios, ws, tmp_path, memory=None, job=None, **kwargs):
    memory = memory or Memory()
    orch = orchestrator(roster, scenarios, memory, tmp_path, **{k: kwargs.pop(k) for k in ("policy", "events")
                                                                 if k in kwargs})
    return orch.run(job or goal_job(), workspace=ws, run_id="r1", **kwargs), memory


def test_end_to_end_plan_work_review_pass(two_family_roster, ws, tmp_path):
    events = []
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed add()."))),
                 "b-small": MockScenario(review_script=CHECKING_REVIEW),
                 "b-large": MockScenario(review_script=CHECKING_REVIEW)}
    result, memory = run(two_family_roster, scenarios, ws, tmp_path, events=events)
    assert result.status == "completed"
    assert result.planning is not None and result.planning.status == "done"
    res = result.subtasks[0]
    assert (res.mode, res.route, res.status, res.review_status) == ("agent", "a-small", "done", "passed")
    assert res.grades == {"a-small": "good"}
    assert res.files_changed == ["calc.py"]
    assert "exit code 0" in res.review_criteria[0]["evidence"]
    assert any(k == "tool" and d["role"] == "reviewer" and d["name"] == "run_command" for k, d in events)
    assert any(k == "planned" for k, _ in events)
    # Working copy: the original folder is untouched, the copy has the fix.
    assert (ws / "calc.py").read_text() == CALC
    assert "return a + b" in (tmp_path / "runs" / "r1" / "workspace" / "calc.py").read_text()
    assert result.changes and result.changes[0].startswith("modified  calc.py")
    assert result.workspace_source == str(ws.resolve())
    trail = [e.event for e in memory.get_audit("r1")]
    assert "agent_tool_call" in trail and "workspace_changes" in trail


def test_in_place_changes_the_folder(two_family_roster, ws, tmp_path):
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed."))),
                 "b-small": MockScenario(review_script=CHECKING_REVIEW)}
    result, _ = run(two_family_roster, scenarios, ws, tmp_path, in_place=True)
    assert result.in_place and result.workspace == str(ws.resolve())
    assert "return a + b" in (ws / "calc.py").read_text()
    assert not (tmp_path / "runs").exists()


def test_fail_then_revise_then_pass(two_family_roster, ws, tmp_path):
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(WRONG_FIX), final_turn("Fixed, all good.")),
                                         revision_script=(tool_turn(("replace_in_file", {
                                             "path": "calc.py", "old_text": "return b - a",
                                             "new_text": "return a + b"})), final_turn("Fixed for real."))),
                 "b-small": MockScenario(review_script=CHECKING_REVIEW)}
    result, memory = run(two_family_roster, scenarios, ws, tmp_path)
    res = result.subtasks[0]
    assert res.status == "done" and res.grades == {"a-small": "ok"}
    assert Ledger(memory).recent("a-small", "coding") == ["ok"]


def test_fail_twice_then_escalate(two_family_roster, ws, tmp_path):
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(WRONG_FIX), final_turn("Fixed, tests pass.")),
                                         revision_script=(tool_turn(WRONG_AGAIN), final_turn("Fixed now."))),
                 "a-large": MockScenario(agent_script=(tool_turn(STRONG_FIX), tool_turn(RUN_CHECK),
                                                       final_turn("Rewrote add(); check passes."))),
                 "b-small": MockScenario(review_script=CHECKING_REVIEW),
                 "b-large": MockScenario(review_script=CHECKING_REVIEW)}
    result, memory = run(two_family_roster, scenarios, ws, tmp_path)
    res = result.subtasks[0]
    assert result.status == "completed"
    assert res.escalated_from == "a-small" and res.route == "a-large"
    assert res.grades == {"a-small": "bad", "a-large": "good"}
    ledger = Ledger(memory)
    assert ledger.recent("a-small", "coding") == ["bad"] and ledger.recent("a-large", "coding") == ["good"]


def test_reviewer_cannot_change_the_workers_folder(two_family_roster, ws, tmp_path):
    vandal = (tool_turn(("run_command", {"command": "python3 -c \"open('calc.py','w').write('x')\""})),
              tool_turn(RUN_CHECK), verdict_turn())
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed."))),
                 "b-small": MockScenario(review_script=vandal), "b-large": MockScenario(review_script=vandal)}
    result, _ = run(two_family_roster, scenarios, ws, tmp_path)
    copy = tmp_path / "runs" / "r1" / "workspace"
    assert (copy / "calc.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert result.changes == [line for line in result.changes if "calc.py" in line]


def test_unparseable_verdict_means_unreviewed(two_family_roster, ws, tmp_path):
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed."))),
                 "b-small": MockScenario(review_script=(final_turn("Looks fine to me."),)),
                 "b-large": MockScenario(review_script=(final_turn("Looks fine to me."),))}
    result, memory = run(two_family_roster, scenarios, ws, tmp_path)
    res = result.subtasks[0]
    assert res.status == "unreviewed" and res.review_status == "unparseable_verdict"
    assert res.grades == {} and Ledger(memory).recent("a-small", "coding") == []


def test_step_limit_writes_no_ledger_entry(two_family_roster, ws, tmp_path):
    policy = dataclasses.replace(POLICY, agent=AgentPolicy(max_steps=2, context_chars=60000, max_tokens=2048))
    looping = tuple(tool_turn(("list_dir", {"path": "."})) for _ in range(6))
    scenarios = {"a-small": MockScenario(agent_script=looping)}
    result, memory = run(two_family_roster, scenarios, ws, tmp_path, policy=policy)
    res = result.subtasks[0]
    assert res.status == "step_limit" and res.grades == {} and res.escalated_from is None
    assert "not graded" in res.error
    assert Ledger(memory).recent("a-small", "coding") == []


def test_budget_stop_inside_agent_subtask_is_partial(two_family_roster, ws, tmp_path):
    looping = tuple(tool_turn(("list_dir", {"path": "."})) for _ in range(40))
    scenarios = {"a-small": MockScenario(agent_script=looping)}
    subtasks = (Subtask(id="first", prompt="Write notes.", task_type="drafting", mode="call", max_tokens=100),
                Subtask(id="second", prompt=GOAL, task_type="coding", depends_on=("first",)))
    job = Job(name="budget", goal="", subtasks=subtasks)
    result, _ = run(two_family_roster, scenarios, ws, tmp_path, job=job, max_iterations=8)
    assert result.status == "partial" and result.stop_reason
    assert result.subtasks[0].mode == "call" and result.subtasks[0].status == "done"


def test_pin_and_demotion_apply_to_agent_subtasks(two_family_roster, ws, tmp_path):
    memory = Memory()
    for _ in range(3):
        Ledger(memory).record("a-small", "coding", "bad")
    scenarios = {"b-large": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed."))),
                 "a-large": MockScenario(review_script=CHECKING_REVIEW, agent_script=(tool_turn(GOOD_FIX),
                                                                                     final_turn("Fixed.")))}
    result, _ = run(two_family_roster, scenarios, ws, tmp_path, memory=memory)
    assert result.subtasks[0].route != "a-small"
    pinned = dataclasses.replace(POLICY, pins={"coding": "b-large"})
    result, _ = run(two_family_roster, scenarios, ws, tmp_path / "p", policy=pinned)
    res = result.subtasks[0]
    assert res.route == "b-large" and res.reviewer == "a-large" and res.status == "done"


def test_single_call_job_unchanged(two_family_roster, tmp_path):
    job = Job(name="plain", goal="", subtasks=(Subtask(id="s", prompt="Say hi", task_type="drafting",
                                                       max_tokens=50),))
    result = orchestrator(two_family_roster, {}, Memory(), tmp_path).run(job)
    assert result.workspace is None and result.changes == []
    assert result.subtasks[0].mode == "call" and result.subtasks[0].steps == 0


def test_job_yaml_workspace_and_mode(tmp_path):
    (tmp_path / "proj").mkdir()
    path = tmp_path / "job.yaml"
    path.write_text("name: j\nworkspace: proj\nsubtasks:\n  - id: a\n    prompt: fix it\n    task_type: coding\n"
                    "    done: [tests pass]\n  - id: b\n    prompt: summarise\n    task_type: drafting\n"
                    "    mode: call\n    depends_on: [a]\n")
    job = load_job(path)
    assert job.workspace == str(tmp_path / "proj")
    assert job.subtasks[0].done_criteria == ("tests pass",) and job.subtasks[1].mode == "call"
    assert job.subtasks[0].effective_mode(True) == "agent" and job.subtasks[1].effective_mode(True) == "call"


def test_parse_agent_verdict_is_strict():
    ok = {"verdict": "pass", "criteria": [{"criterion": "c", "met": True, "evidence": "ran x: exit 0"}],
          "findings": []}
    assert parse_agent_verdict(json.dumps(ok), ("c",)).passed
    mixed = dict(ok, criteria=[{"criterion": "c", "met": False, "evidence": "exit 1"}])
    verdict = parse_agent_verdict(json.dumps(mixed), ("c",))
    assert verdict.parsed and not verdict.passed
    assert not parse_agent_verdict(json.dumps(ok), ("c", "d")).parsed
    assert not parse_agent_verdict('{"verdict": "pass", "criteria": [', ("c",)).parsed
    no_evidence = dict(ok, criteria=[{"criterion": "c", "met": True, "evidence": ""}])
    assert not parse_agent_verdict(json.dumps(no_evidence), ("c",)).parsed


def test_cli_run_workspace_prints_copy_and_changes(ws, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    job = tmp_path / "job.yaml"
    job.write_text(f"name: cli-ws\ngoal: {GOAL}\ntask_type: coding\n")
    code = main(["run", str(job), "--mock", "--workspace", str(ws), "--yes", "--db", str(tmp_path / "m.db"),
                 "--run-id", "c1", "--runs-dir", str(tmp_path / "runs")])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "on a working copy" in out and "Working copy:" in out and "was not changed" in out
    assert "worker" in out and "list_dir" in out and "verdict from" in out
