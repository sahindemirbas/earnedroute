"""review.require_receipt: an agent-mode pass counts only with a passing check receipt on the reviewed files."""

from __future__ import annotations

import dataclasses

import pytest

from earnedroute.approval import Policy, PolicyError, load_policy
from earnedroute.ledger import Ledger
from earnedroute.memory import Memory
from earnedroute.planner import Job, Subtask
from earnedroute.providers import MockScenario, final_turn, tool_turn
from earnedroute.providers.mock import verdict_turn
from earnedroute.review import RECEIPT_RECHECK_MARKER

from .conftest import POLICY_YAML, ROOT
from .test_workspace_jobs import CALC, CHECK, CHECKING_REVIEW, GOOD_FIX, RUN_CHECK, orchestrator

POLICY = load_policy(POLICY_YAML)
OFF = dataclasses.replace(POLICY, review=dataclasses.replace(POLICY.review, require_receipt=False))
CRITERION = "`python3 check.py` exits 0"
WORKER = MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed add().")))
# Passes after only reading a file: a claim with no check behind it.
TRUSTING = (tool_turn(("read_file", {"path": "calc.py"})), verdict_turn())
# Runs a command that passes but is not the done criterion.
OTHER_COMMAND = (tool_turn(("run_command", {"command": "ls"})), verdict_turn())


def scenarios(review, recheck=None):
    reviewer = MockScenario(review_script=review, recheck_script=recheck)
    return {"a-small": WORKER, "b-small": reviewer, "b-large": reviewer}


def job():
    return Job(
        name="ws-job",
        goal="fix calc",
        subtasks=(Subtask("s0", "Make check.py pass.", "coding", done_criteria=(CRITERION,)),),
    )


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "check.py").write_text(CHECK)
    return root


def run(roster, scen, ws, tmp_path, policy=POLICY):
    memory = Memory()
    orch = orchestrator(roster, scen, memory, tmp_path, policy=policy)
    result = orch.run(job(), workspace=ws, run_id="r1")
    return result, memory


def reviewer_calls(memory):
    return [e for e in memory.get_audit("r1") if e.event == "model_call" and e.data.get("role") == "reviewer"]


def test_shipped_policy_turns_it_on_and_code_default_is_off():
    assert POLICY.review.require_receipt is True
    assert load_policy(ROOT / "src" / "earnedroute" / "defaults" / "policy.yaml").review.require_receipt is True
    assert Policy().review.require_receipt is False
    assert Policy.from_dict({"default": "auto"}).review.require_receipt is False
    with pytest.raises(PolicyError, match="require_receipt"):
        Policy.from_dict({"default": "auto", "review": {"require_receipt": "yes"}})


def test_pass_with_receipt_is_accepted(two_family_roster, ws, tmp_path):
    result, memory = run(two_family_roster, scenarios(CHECKING_REVIEW), ws, tmp_path)
    res = result.subtasks[0]
    assert res.status == "done" and res.review_status == "passed" and res.grades == {"a-small": "good"}
    assert not [e for e in memory.get_audit("r1") if e.event == "review_without_receipt"]


def test_pass_without_receipt_is_asked_again_and_accepted_with_one(two_family_roster, ws, tmp_path):
    recheck = (tool_turn(RUN_CHECK), verdict_turn())
    result, memory = run(two_family_roster, scenarios(TRUSTING, recheck), ws, tmp_path)
    res = result.subtasks[0]
    assert res.status == "done" and res.review_status == "passed" and res.grades == {"a-small": "good"}
    assert [c["state"] for c in res.checks] == ["passed"]
    events = [e for e in memory.get_audit("r1") if e.event == "review_without_receipt"]
    assert [(e.data["attempt"], e.data["action"]) for e in events] == [(1, "asked again")]
    assert events[0].data["commands"] == ["python3 check.py"]


def test_pass_without_receipt_twice_is_unreviewed_and_not_graded(two_family_roster, ws, tmp_path):
    result, memory = run(two_family_roster, scenarios(TRUSTING), ws, tmp_path)
    res = result.subtasks[0]
    assert res.status == "unreviewed" and res.review_status == "no_receipt"
    assert res.grades == {} and Ledger(memory).recent("a-small", "coding") == []
    assert res.escalated_from is None
    events = [e for e in memory.get_audit("r1") if e.event == "review_without_receipt"]
    assert [(e.data["attempt"], e.data["action"]) for e in events] == [(1, "asked again"), (2, "unreviewed")]
    assert len(reviewer_calls(memory)) == 4  # two turns, twice


def test_recheck_brief_names_the_criterion_command(two_family_roster, ws, tmp_path):
    memory = Memory()
    orch = orchestrator(two_family_roster, scenarios(TRUSTING), memory, tmp_path)
    orch.run(job(), workspace=ws, run_id="r1")
    firsts = [c.messages[0].content for c in orch.providers["mock"].calls if c.messages]
    rechecks = [m for m in firsts if RECEIPT_RECHECK_MARKER in m]
    assert rechecks and all("`python3 check.py`" in m for m in rechecks)


def test_a_passing_command_that_is_not_a_done_criterion_is_not_enough(two_family_roster, ws, tmp_path):
    result, _ = run(two_family_roster, scenarios(OTHER_COMMAND), ws, tmp_path)
    res = result.subtasks[0]
    assert res.review_status == "no_receipt" and res.grades == {}
    assert [c["command"] for c in res.checks] == ["ls", "ls"]


def test_option_off_keeps_the_old_rule(two_family_roster, ws, tmp_path):
    result, memory = run(two_family_roster, scenarios(TRUSTING), ws, tmp_path, policy=OFF)
    res = result.subtasks[0]
    assert res.status == "done" and res.review_status == "passed" and res.grades == {"a-small": "good"}
    assert res.checks == []
    assert not [e for e in memory.get_audit("r1") if e.event == "review_without_receipt"]
    assert len(reviewer_calls(memory)) == 2


def test_failed_verdict_without_receipt_is_unchanged(two_family_roster, ws, tmp_path):
    fail = (
        final_turn(
            '{"verdict": "fail", "criteria": [{"criterion": "'
            + CRITERION.replace("`", "`")
            + '", "met": false, "evidence": "read calc.py"}], "findings": ["wrong"]}'
        ),
    )
    result, memory = run(two_family_roster, scenarios(fail), ws, tmp_path)
    res = result.subtasks[0]
    assert res.review_status == "failed"
    assert not [e for e in memory.get_audit("r1") if e.event == "review_without_receipt"]
