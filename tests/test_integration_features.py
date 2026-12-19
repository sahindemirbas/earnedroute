"""The merged features together: learned routing, roles and risk, parallel, pre-check, receipts, resume, lessons."""

from __future__ import annotations

import dataclasses
import threading

import pytest
import yaml

from earnedroute.approval import Policy, approve_all, load_policy
from earnedroute.cli import format_run_summary, main
from earnedroute.lessons import APPROVED, LessonStore
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, Subtask, load_job
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.providers.mock import verdict_turn
from earnedroute.proxy import load_serve_config

from .conftest import POLICY_YAML, ROSTER_YAML, SAMPLE_JOB, simple_job
from .test_learned_routing import _demote
from .test_workspace_jobs import CALC, CHECK, CHECKING_REVIEW, GOOD_FIX

CRITERION = "`python3 check.py` exits 0"
KNOWN = {
    "done",
    "unreviewed",
    "precheck_passed",
    "failed",
    "review_failed",
    "skipped",
    "conflict",
    "truncated",
    "step_limit",
    "interrupted",
    "not_run",
}

EVERYTHING = {
    "default": "needs_approval",
    "actions": {"generate": "auto", "tool": "auto", "summarise": "auto"},
    "routing": {"learned": True, "min_samples": 2, "min_success_bound": 0.1, "probe_every": 1},
    "roles": {"plan_verifier": "b-large", "security_reviewer": "b-large"},
    "plan_verifier": {"enabled": True, "on_revise": "proceed"},
    "effort": {"worker": "medium", "reviewer": "high"},
    "risk": {
        "default": "medium",
        "high_paths": ["*secret*"],
        "review": {"low": "checks", "medium": "review", "high": "thorough"},
    },
    "parallel": {"max_workers": 2},
    "precheck": True,
    "lessons": {"enabled": True, "extract": "model", "max_inject": 2},
    "commands": {"allow": ["python3"], "sandbox": "off"},
    "serve": {"default_task_type": "reasoning"},
}


def scenarios():
    return {
        "a-small": MockScenario(agent_script=(tool_turn(GOOD_FIX), final_turn("Fixed add()."))),
        "b-small": MockScenario(review_script=CHECKING_REVIEW),
        "b-large": MockScenario(review_script=CHECKING_REVIEW),
    }


def make(roster, policy, memory=None, tmp_path=None, provider=None, **kwargs):
    return Orchestrator(
        roster,
        {"mock": provider or MockProvider(scenarios())},
        memory=memory or Memory(),
        policy=policy,
        approval=kwargs.pop("approval", approve_all),
        sleep=lambda s: None,
        runs_dir=(tmp_path / "runs") if tmp_path is not None else "runs",
        **kwargs,
    )


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "check.py").write_text(CHECK)
    return root


def coherent(result, memory):
    assert result.status in ("completed", "partial", "failed")
    assert {s.status for s in result.subtasks} <= KNOWN
    assert len(memory.get_subtasks(result.run_id)) >= len(result.subtasks)
    events = [e.event for e in memory.get_audit(result.run_id)]
    assert events.count("run_started") == 1 and events.count("run_finished") == 1
    assert events.count("subtask_finished") == sum(s.status != "not_run" for s in result.subtasks)
    format_run_summary(result, "mock")
    result.to_dict()


def test_every_section_parses_from_one_file_and_both_copies_match(tmp_path):
    from .conftest import ROOT

    assert (ROOT / "config" / "policy.yaml").read_bytes() == (
        ROOT / "src" / "earnedroute" / "defaults" / "policy.yaml"
    ).read_bytes()
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(EVERYTHING))
    policy = load_policy(path)
    assert policy.routing.learned and policy.parallel.max_workers == 2 and policy.precheck
    assert policy.lessons.enabled and policy.roles.plan_verifier.enabled and policy.roles.risk.configured
    assert load_serve_config(path).default_task_type == "reasoning"


def test_everything_on_goal_only_job(two_family_roster):
    memory = Memory()
    orch = make(two_family_roster, Policy.from_dict(EVERYTHING), memory)
    result = orch.run(Job(name="goal", goal="Extract the dates, then draft a short note about them."))
    coherent(result, memory)
    assert result.plan_verification and result.subtasks


def test_everything_on_workspace_job(two_family_roster, ws, tmp_path):
    memory = Memory()
    job = Job(
        name="ws",
        goal="fix calc",
        subtasks=tuple(
            Subtask(
                f"s{i}",
                f"Make check.py pass (step {i}).",
                "coding",
                done_criteria=(CRITERION,),
                depends_on=("s0",) if i == 2 else (),
            )
            for i in range(3)
        ),
    )
    result = make(two_family_roster, Policy.from_dict(EVERYTHING), memory, tmp_path).run(job, workspace=ws)
    coherent(result, memory)
    # s0 and s1 fix the same line in isolated copies: the one merged second is a conflict, not a silent overwrite
    assert sorted(result.get(i).status for i in ("s0", "s1")) in (["conflict", "done"], ["done", "done"])
    assert result.get("s2").status in ("precheck_passed", "skipped")
    assert all(s.risk and s.review_depth for s in result.subtasks if s.status == "done")


def test_parallel_with_precheck_skips_and_unblocks_dependants(two_family_roster, ws, tmp_path):
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    job = Job(
        name="ws",
        goal="",
        subtasks=(
            Subtask("a", "Make check.py pass.", "coding", done_criteria=(CRITERION,)),
            Subtask("b", "Make check.py pass too.", "coding", done_criteria=(CRITERION,)),
            Subtask("c", "Then keep it passing.", "coding", done_criteria=(CRITERION,), depends_on=("a", "b")),
        ),
    )
    policy = dataclasses.replace(
        Policy.from_dict({"actions": {"generate": "auto"}, "parallel": {"max_workers": 2}}), precheck=True
    )
    provider = MockProvider(scenarios())
    result = make(two_family_roster, policy, Memory(), tmp_path, provider).run(job, workspace=ws)
    assert [s.status for s in result.subtasks] == ["precheck_passed"] * 3
    assert result.status == "completed" and provider.calls == []


def _independent(n):
    return Job(
        name="ind",
        goal="",
        subtasks=tuple(Subtask(f"s{i}", f"Task number {i}", "extraction", max_tokens=100) for i in range(n)),
    )


def test_parallel_resume_after_budget_stop_reruns_nothing_finished(two_family_roster):
    policy = Policy.from_dict({"actions": {"generate": "auto"}, "parallel": {"max_workers": 2}})
    full = make(two_family_roster, policy).run(_independent(4))
    one = max(s.cost_usd for s in full.subtasks)
    for factor in range(2, 40):  # the smallest budget that lets some, but not all, subtasks finish
        memory = Memory()
        stopped = make(two_family_roster, policy, memory).run(_independent(4), run_id="r1", budget_usd=one * factor / 2)
        finished = {s.subtask_id for s in stopped.subtasks if s.status == "done"}
        if finished:
            break
    assert stopped.stop_reason == "budget_exhausted"
    assert finished and len(finished) < 4
    provider = MockProvider()
    result = make(two_family_roster, policy, memory, provider=provider).resume("r1", budget_usd=1.0)
    assert result.status == "completed" and result.resumed
    prompts = " ".join(str(c.messages) for c in provider.calls)
    for sid in finished:
        assert f"Task number {sid[1:]}" not in prompts
        assert result.get(sid).cost_usd == stopped.get(sid).cost_usd


def test_parallel_workspace_run_receipts_verify_valid(two_family_roster, tmp_path, capsys):
    root = tmp_path / "ws2"
    root.mkdir()
    for name in ("one", "two"):
        (root / f"{name}.py").write_text("def add(a, b):\n    return a - b\n")
        (root / f"check_{name}.py").write_text(
            f"import sys\nfrom {name} import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n"
        )
    fix = {
        n: ("replace_in_file", {"path": f"{n}.py", "old_text": "return a - b", "new_text": "return a + b"})
        for n in ("one", "two")
    }
    (root / "smoke.py").write_text("import one\nimport two\n")
    review = (tool_turn(("run_command", {"command": "python3 smoke.py"})), verdict_turn())
    job = Job(
        name="ws",
        goal="",
        subtasks=tuple(
            Subtask(n, f"Fix {n}.py.", "coding", route=r, done_criteria=("`python3 smoke.py` exits 0",))
            for n, r in (("one", "a-small"), ("two", "a-large"))
        ),
    )
    db = tmp_path / "er.db"
    policy = Policy.from_dict(
        {"actions": {"generate": "auto"}, "parallel": {"max_workers": 2}, "commands": {"allow": ["python3"]}}
    )
    provider = MockProvider(
        {
            "a-small": MockScenario(agent_script=(tool_turn(fix["one"]), final_turn("ok"))),
            "a-large": MockScenario(agent_script=(tool_turn(fix["two"]), final_turn("ok"))),
            "b-small": MockScenario(review_script=review),
            "b-large": MockScenario(review_script=review),
        }
    )
    with Memory(db) as memory:
        result = make(two_family_roster, policy, memory, tmp_path, provider).run(job, workspace=root, run_id="p1")
    assert result.status in ("completed", "partial")
    assert [s.status for s in result.subtasks] == ["done", "done"] and result.evidence == "current"
    kinds = [c["kind"] for s in result.subtasks for c in s.checks]
    assert kinds.count("review_command") == 2 and kinds.count("merge_check") == 2
    capsys.readouterr()
    code = main(["receipts", "p1", "--verify", "--db", str(db)])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "stale" not in out and "re-ran it on the merged files" in out
    (root.parent / "runs" / "p1" / "workspace" / "one.py").write_text("x = 1\n")
    assert main(["receipts", "p1", "--verify", "--db", str(db)]) != 0
    assert "stale" in capsys.readouterr().out


def test_lessons_injected_and_uses_recorded_under_parallel(two_family_roster):
    memory = Memory()
    store = LessonStore.for_memory(memory)
    lid, _ = store.add_candidate("extraction", "Quote the source line for each date.", source="rule")
    store.set_status(lid, APPROVED)
    policy = Policy.from_dict(
        {"actions": {"generate": "auto"}, "parallel": {"max_workers": 3}, "lessons": {"enabled": True}}
    )
    result = make(two_family_roster, policy, memory).run(_independent(4), run_id="L1")
    assert all(s.lessons == [lid] for s in result.subtasks)
    assert store.get(lid).injected == 4
    assert sum(e.event == "lessons_injected" for e in memory.get_audit("L1")) == 4


def test_probe_counter_follows_plan_order_under_parallel(two_family_roster, monkeypatch):
    import earnedroute.assignment as assignment_module

    plain = assignment_module.estimate_subtask
    later_went = threading.Event()

    def slow_first(subtask, **kwargs):  # s0 reaches the probe counter late unless assignment is ordered
        if subtask.id == "s0":
            later_went.wait(0.3)
        else:
            later_went.set()
        return plain(subtask, **kwargs)

    monkeypatch.setattr(assignment_module, "estimate_subtask", slow_first)
    policy = Policy.from_dict(
        {"actions": {"generate": "auto"}, "parallel": {"max_workers": 2}, "routing": {"probe_every": 2}}
    )
    for _ in range(3):
        memory = Memory()
        _demote(memory)
        result = make(two_family_roster, policy, memory).run(_independent(2))
        assert [s.probe for s in result.subtasks] == [None, "a-small"]


def test_default_sections_give_byte_identical_output(tmp_path):
    roster = __import__("earnedroute.roster", fromlist=["load_roster"]).load_roster(ROSTER_YAML)
    full = yaml.safe_load(POLICY_YAML.read_text())
    bare = {
        k: v
        for k, v in full.items()
        if k not in ("routing", "lessons", "serve", "parallel", "precheck", "roles", "plan_verifier", "effort", "risk")
    }
    outputs = []
    for data in (full, bare):
        orch = Orchestrator(
            roster,
            {"mock": MockProvider()},
            memory=Memory(),
            policy=Policy.from_dict(data),
            approval=approve_all,
            sleep=lambda s: None,
            runs_dir=tmp_path / "runs",
        )
        outputs.append(format_run_summary(orch.run(load_job(SAMPLE_JOB), run_id="same"), "mock"))
    assert outputs[0] == outputs[1]


def test_simple_job_still_runs_sequentially(two_family_roster):
    result = make(two_family_roster, Policy.from_dict({"actions": {"generate": "auto"}})).run(simple_job(2))
    assert result.status == "completed"


@pytest.mark.parametrize("workers", [1, 2])
def test_failing_lesson_hook_keeps_the_subtask_record(two_family_roster, workers):
    memory = Memory()
    policy = Policy.from_dict(
        {"actions": {"generate": "auto"}, "parallel": {"max_workers": workers}, "lessons": {"enabled": True}}
    )
    orch = make(two_family_roster, policy, memory)

    def broken(*args, **kwargs):
        raise RuntimeError("lesson store unavailable")

    orch.lessons.after_subtask = broken
    result = orch.run(_independent(2), run_id="H1")
    assert result.status == "completed"
    assert {row["subtask_id"] for row in memory.get_subtasks("H1")} >= {"s0", "s1"}
    failures = [e for e in memory.get_audit("H1") if e.event == "lesson_hook_failed"]
    assert len(failures) == 2
    assert orch.run_state.load("H1").results.keys() >= {"s0", "s1"}


def test_summary_shows_new_fields_only_when_present(two_family_roster):
    plain = make(two_family_roster, Policy.from_dict({"actions": {"generate": "auto"}}), Memory()).run(_independent(1))
    text = format_run_summary(plain, "mock")
    assert "Resumed:" not in text and "Evidence:" not in text and "checks " not in text and "lessons " not in text
    plain.resumed, plain.evidence = True, "current"
    plain.subtasks[0].checks = [{"state": "passed"}, {"state": "passed"}, {"state": "failed"}]
    plain.subtasks[0].lessons = [3]
    plain.plan_verification = [{"verifier": "b-small", "status": "approved"}]
    text = format_run_summary(plain, "mock")
    assert "Resumed: yes" in text and "Evidence: current" in text
    assert "Plan verification by b-small: approved" in text
    assert "s0: checks 1 failed, 2 passed; lessons 3" in text


def test_mock_latency_is_off_by_default_and_waits_per_call_when_set():
    from earnedroute.providers.base import CompletionRequest

    waits = []
    MockProvider(sleep=waits.append).complete(CompletionRequest(model="m", prompt="hi"))
    assert waits == []
    MockProvider(latency_s=0.2, sleep=waits.append).complete(CompletionRequest(model="m", prompt="hi"))
    assert waits == [0.2]


def test_parallel_stop_mid_subtask_drops_its_copy_and_resume_restarts_it(two_family_roster, ws, tmp_path):
    class StopAfterTheFix(MockProvider):  # the worker has written its fix, then the run is stopped
        def complete(self, request):
            if request.model == "a-small" and any(m.role == "tool" for m in request.messages or ()):
                raise KeyboardInterrupt
            return super().complete(request)

    job = Job(
        name="ws",
        goal="",
        subtasks=(
            Subtask("a", "Make check.py pass.", "coding", route="a-small", done_criteria=(CRITERION,)),
            Subtask("b", "Also make check.py pass.", "coding", route="a-small", done_criteria=(CRITERION,)),
            Subtask("c", "Keep it passing.", "coding", done_criteria=(CRITERION,), depends_on=("a", "b")),
        ),
    )
    policy = Policy.from_dict(
        {"actions": {"generate": "auto"}, "parallel": {"max_workers": 2}, "commands": {"allow": ["python3"]}}
    )
    memory = Memory()
    stopped = make(two_family_roster, policy, memory, tmp_path, StopAfterTheFix(scenarios())).run(
        job, workspace=ws, run_id="X1"
    )
    assert stopped.stop_reason == "interrupted" and stopped.get("a").status == "interrupted"
    assert stopped.get("c").status == "not_run"
    assert (tmp_path / "runs" / "X1" / "workspace" / "calc.py").read_text() == CALC  # half-done work dropped
    assert "isolated_copy_dropped" in [e.event for e in memory.get_audit("X1")]
    resumed = make(two_family_roster, policy, memory, tmp_path).resume("X1")  # no --accept-workspace-changes
    assert resumed.resumed and resumed.stop_reason is None
    # a and b redo the same fix in parallel copies: one merges, the other is a conflict (not a silent overwrite)
    assert sorted(resumed.get(i).status for i in "ab") in (["conflict", "done"], ["done", "done"])
