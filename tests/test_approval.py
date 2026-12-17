import pytest

from earnedroute.approval import (
    ApprovalDecision,
    ApprovalGate,
    Policy,
    PolicyError,
    ProposedAction,
    deny_all,
    load_policy,
    make_stdin_approver,
)
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, Subtask
from earnedroute.providers import MockProvider

from .conftest import POLICY_YAML

POLICY = Policy(actions={"generate": "auto", "publish": "needs_approval", "wipe": "forbidden"})


class Recorder:
    def __init__(self, decision):
        self.decision = decision
        self.seen = []

    def __call__(self, action):
        self.seen.append(action)
        return self.decision


def action(kind):
    return ProposedAction(kind, "s1", {"prompt": "original", "target": "a.md"})


def test_auto_does_not_ask():
    cb = Recorder(ApprovalDecision.reject())
    result = ApprovalGate(POLICY, cb).review(action("generate"))
    assert result.allowed and result.status == "auto" and cb.seen == []


def test_approve_reject_edit():
    assert ApprovalGate(POLICY, Recorder(ApprovalDecision.approve())).review(action("publish")).allowed
    rejected = ApprovalGate(POLICY, Recorder(ApprovalDecision.reject("no"))).review(action("publish"))
    assert not rejected.allowed and rejected.status == "rejected" and rejected.note == "no"
    edited = ApprovalGate(POLICY, Recorder(ApprovalDecision.edit({"prompt": "new"}))).review(action("publish"))
    assert edited.allowed and edited.status == "edited" and edited.payload == {"prompt": "new"}


def test_forbidden_never_reaches_callback():
    cb = Recorder(ApprovalDecision.approve())
    result = ApprovalGate(POLICY, cb).review(action("wipe"))
    assert not result.allowed and result.status == "forbidden" and cb.seen == []


def test_unknown_action_uses_default_and_default_callback_denies():
    result = ApprovalGate(POLICY).review(action("something_new"))
    assert not result.allowed and result.status == "rejected"
    assert deny_all(action("x")).verdict == "reject"


def test_broken_callback_fails_closed():
    def boom(a):
        raise RuntimeError("approver crashed")

    result = ApprovalGate(POLICY, boom).review(action("publish"))
    assert not result.allowed and "crashed" in result.note


def test_stdin_approver_edit_and_eof():
    answers = iter(["x", "e", "write it in French"])
    approver = make_stdin_approver(input_fn=lambda prompt: next(answers), output_fn=lambda s: None)
    decision = approver(action("publish"))
    assert decision.verdict == "edit"
    assert decision.payload == {"prompt": "write it in French", "target": "a.md"}

    def eof(prompt):
        raise EOFError

    assert make_stdin_approver(eof, lambda s: None)(action("publish")).verdict == "reject"


def test_policy_file_and_validation():
    policy = load_policy(POLICY_YAML)
    assert policy.mode_for("send_email") == "forbidden"
    assert policy.mode_for("unknown") == "needs_approval"
    with pytest.raises(PolicyError):
        Policy.from_dict({"actions": {"x": "maybe"}})


def _job(action_type):
    sub = Subtask(id="pub", prompt="original prompt", capability="extraction", difficulty="low",
                  action=action_type)
    return Job("j", "", (sub,))


def test_orchestrator_uses_edited_payload(two_family_matrix):
    provider = MockProvider()
    edit = Recorder(ApprovalDecision.edit({"prompt": "EDITED prompt from a human"}))
    orch = Orchestrator(two_family_matrix, {"mock": provider}, policy=POLICY, approval=edit)
    result = orch.run(_job("publish"))
    assert result.subtasks[0].approval_status == "edited"
    assert provider.calls[0].prompt.startswith("EDITED prompt from a human")


def test_orchestrator_rejected_and_forbidden_make_no_calls(two_family_matrix):
    for kind, status in (("publish", "rejected"), ("wipe", "forbidden")):
        provider = MockProvider()
        orch = Orchestrator(two_family_matrix, {"mock": provider}, policy=POLICY)
        result = orch.run(_job(kind))
        assert result.subtasks[0].status == status
        assert provider.calls == []


def test_stdin_approver_json_edit_merges_fields():
    answers = iter(["e", '{"target": "b.md"}'])
    approver = make_stdin_approver(input_fn=lambda prompt: next(answers), output_fn=lambda s: None)
    decision = approver(action("publish"))
    assert decision.payload == {"prompt": "original", "target": "b.md"}
