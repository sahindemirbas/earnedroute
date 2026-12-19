"""Regression tests for defects found in an independent review."""

import json
import os
import time
import zipfile
from pathlib import Path

import pytest
import yaml

from earnedroute import config
from earnedroute.approval import Policy, deny_all
from earnedroute.budget import BudgetBreaker
from earnedroute.cli import main
from earnedroute.evaluation import json_from, run_python_function
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import (
    DOCUMENT_CONTEXT_CHARS,
    PLAN_MARKER,
    AssignmentPlanner,
    Job,
    PlanValidationError,
    build_assignment_prompt,
    extract_json_object,
    parse_assignment,
    parse_job,
)
from earnedroute.providers import MockProvider, MockScenario, build_providers
from earnedroute.providers.base import CompletionRequest, CompletionResponse
from earnedroute.review import build_review_prompt
from earnedroute.selection import RouteSelector, estimate_tokens

from .conftest import SAMPLE_JOB, make_roster, route, simple_job

GOAL = Job(name="g", goal="Summarise a supplier delivery and draft a note.", subtasks=())


def plan_json(*steps) -> str:
    return json.dumps(
        {
            "subtasks": [
                {
                    "id": sid,
                    "task_type": tt,
                    "route": rt,
                    "brief": "Do it.",
                    "reason": "fits",
                    "depends_on": [],
                    "action": action,
                }
                for sid, tt, rt, action in steps
            ]
        }
    )


class ScriptedPlanProvider(MockProvider):
    """Mock provider whose orchestrator replies come from a fixed list."""

    def __init__(self, replies, scenarios=None):
        super().__init__(scenarios)
        self.replies = list(replies)

    def complete(self, request):
        if PLAN_MARKER in request.prompt:
            self.calls.append(request)
            text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
            return CompletionResponse(text=text, model=request.model, input_tokens=10, output_tokens=10, simulated=True)
        return super().complete(request)


# 1. Ollama provider construction


def _ollama_roster(**extra):
    return make_roster(route("local", "llama", 1, 0, 0, ["extraction"], provider="ollama", model_id="llama3", **extra))


def test_ollama_route_base_url_with_host_set_does_not_crash():
    providers, skipped = build_providers(
        _ollama_roster(base_url="http://box:11434"), env={"OLLAMA_HOST": "other:11434"}
    )
    assert not skipped and next(iter(providers.values())).base_url == "http://box:11434"


def test_ollama_route_base_url_without_host_is_configured():
    providers, skipped = build_providers(_ollama_roster(base_url="http://box:11434"), env={})
    assert not skipped and next(iter(providers.values())).base_url == "http://box:11434"


def test_ollama_host_without_scheme_is_normalised():
    providers, _ = build_providers(_ollama_roster(), env={"OLLAMA_HOST": "box:11434"})
    assert next(iter(providers.values())).base_url == "http://box:11434"
    _, skipped = build_providers(_ollama_roster(), env={})
    assert "OLLAMA_HOST" in skipped["local"]


# 2. Pins and actions in orchestrator plans


def test_assignment_must_respect_pin(two_family_roster):
    sel = RouteSelector(two_family_roster, pins={"extraction": "b-small"})
    with pytest.raises(PlanValidationError, match="pinned"):
        parse_assignment(plan_json(("a", "extraction", "a-small", "generate")), sel, 8)
    assert parse_assignment(plan_json(("a", "extraction", "b-small", "generate")), sel, 8)[0].route == "b-small"


def test_assignment_rejects_undeclared_action(two_family_roster):
    sel = RouteSelector(two_family_roster)
    with pytest.raises(PlanValidationError, match="action"):
        parse_assignment(plan_json(("a", "extraction", "a-small", "wire_money")), sel, 8)
    plan = parse_assignment(
        plan_json(("a", "extraction", "a-small", "publish_report")),
        sel,
        8,
        allowed_actions={"generate", "publish_report"},
    )
    assert plan[0].action == "publish_report"


def test_orchestrator_path_respects_pin(two_family_roster):
    provider = ScriptedPlanProvider(
        [plan_json(("a", "extraction", "a-small", "generate")), plan_json(("a", "extraction", "b-small", "generate"))]
    )
    memory = Memory()
    policy = Policy(actions={"generate": "auto"}, pins={"extraction": "b-small"})
    result = Orchestrator(two_family_roster, {"mock": provider}, memory=memory, policy=policy).run(GOAL)
    assert result.get("a").route == "b-small"
    rejected = [e for e in memory.get_audit(result.run_id) if e.event == "plan_rejected"]
    assert len(rejected) == 1 and "pinned" in rejected[0].data["error"]


def test_orchestrator_action_needing_approval_goes_through_gate(two_family_roster):
    provider = ScriptedPlanProvider([plan_json(("a", "extraction", "a-small", "publish_report"))])
    policy = Policy(actions={"generate": "auto", "publish_report": "needs_approval"})
    result = Orchestrator(two_family_roster, {"mock": provider}, policy=policy, approval=deny_all).run(GOAL)
    assert result.get("a").status == "rejected"


# 3. Fallback for goal-only jobs


def test_invalid_plans_fall_back_to_one_subtask(two_family_roster):
    memory = Memory()
    provider = MockProvider({"a-large": MockScenario(invalid_plan_times=5)})
    result = Orchestrator(two_family_roster, {"mock": provider}, memory=memory).run(GOAL)
    assert result.status == "completed" and result.stop_reason is None
    assert [(s.subtask_id, s.task_type) for s in result.subtasks] == [("goal", "reasoning")]
    assert result.plan_source == "fallback" and any("fell back" in n for n in result.notes)
    assert any(e.event == "plan_fallback" for e in memory.get_audit(result.run_id))


def test_fallback_uses_job_task_type_and_runs_without_orchestrator():
    roster = make_roster(route("x", "a", 1, 1, 1, ["extraction"]), route("y", "b", 1, 1, 1, ["review"]))
    job = parse_job({"name": "g", "goal": "Pull the totals.", "task_type": "extraction"})
    result = Orchestrator(roster, {"mock": MockProvider()}).run(job)
    assert result.status == "completed" and result.subtasks[0].task_type == "extraction"
    assert result.subtasks[0].route == "x"


def test_goal_only_fails_when_no_route_at_all():
    roster = make_roster(route("x", "a", 1, 1, 1, ["extraction"]))
    result = Orchestrator(roster, {}).run(GOAL)
    assert result.status == "failed" and result.stop_reason == "planning_failed"


# 4. Budget


def test_estimate_is_conservative():
    assert estimate_tokens("a" * 300) >= 100
    assert estimate_tokens("\u00e9" * 300) >= 200


def test_breaker_records_overrun():
    b = BudgetBreaker(1.0)
    b.charge(0.4)
    assert b.overrun_usd == 0
    b.charge(0.9)
    assert b.overrun_usd == pytest.approx(0.3)


class UnderReportingProvider(MockProvider):
    """Reports far more input tokens than the prompt suggests, so the estimate undershoots."""

    def complete(self, request):
        resp = super().complete(request)
        return CompletionResponse(
            text=resp.text,
            model=resp.model,
            input_tokens=resp.input_tokens * 50,
            output_tokens=resp.output_tokens,
            simulated=True,
        )


@pytest.mark.parametrize("n, status, stop", [(1, "completed", None), (3, "partial", "budget_exhausted")])
def test_overrun_is_reported(n, status, stop):
    roster = make_roster(route("pricey", "alpha", 1, 1000.0, 1.0, ["extraction"]))
    memory = Memory()
    orch = Orchestrator(roster, {"mock": UnderReportingProvider()}, memory=memory, review_enabled=False)
    result = orch.run(simple_job(n), budget_usd=0.5)
    assert result.spent_usd > 0.5
    assert result.status == status and result.stop_reason == stop
    assert any("over the budget" in n for n in result.notes)
    events = [e for e in memory.get_audit(result.run_id) if e.event == "budget_overrun"]
    assert events and events[0].data["overrun_usd"] > 0


def test_budget_stops_the_planning_call(two_family_roster):
    provider = MockProvider()
    result = Orchestrator(two_family_roster, {"mock": provider}).run(GOAL, budget_usd=0.000001)
    assert result.stop_reason == "budget_exhausted" and result.status == "failed"
    assert result.planning.status == "interrupted" and provider.calls == [] and result.spent_usd == 0


def test_budget_stops_escalation():
    roster = make_roster(
        route("cheap", "alpha", 1, 0.1, 0.1, ["extraction"], escalate_to="huge"),
        route("huge", "alpha", 2, 0.1, 1_000_000.0, ["extraction"]),
        route("rev", "beta", 1, 0.1, 0.1, ["review"]),
    )
    provider = MockProvider({"cheap": MockScenario(wrong_answer_when="Task number")})
    memory = Memory()
    result = Orchestrator(roster, {"mock": provider}, memory=memory).run(simple_job(1), budget_usd=1.0)
    assert result.stop_reason == "budget_exhausted" and result.spent_usd <= 1.0
    assert "huge" not in {c.model for c in provider.calls}
    assert result.subtasks[0].escalated_from == "cheap"


# 5. CLI errors


def test_malformed_policy_yaml_is_one_line_error(tmp_path, capsys):
    bad = tmp_path / "policy.yaml"
    bad.write_text("actions: [unclosed\n", encoding="utf-8")
    code = main(["run", str(SAMPLE_JOB), "--mock", "--yes", "--policy", str(bad), "--db", str(tmp_path / "a.db")])
    err = capsys.readouterr().err
    assert code == 2 and err.startswith("error:") and "Traceback" not in err


def test_bad_db_path_is_one_line_error(tmp_path, capsys):
    code = main(["ledger", "--db", str(tmp_path / "missing" / "dir" / "a.db")])
    err = capsys.readouterr().err
    assert code == 2 and err.startswith("error:") and len(err.strip().splitlines()) == 1


# 6. JSON extraction


def test_extract_json_object_with_braces_in_prose():
    text = 'Plan {draft} below. {"subtasks": [1]} Done {ok}.'
    assert extract_json_object(text) == {"subtasks": [1]}
    fenced = 'Note {x}\n```json\n{"subtasks": [2]}\n```\n{"subtasks": [3]}'
    assert extract_json_object(fenced) == {"subtasks": [2]}
    assert json_from('Totals {see below}: {"total": 4} and {more}') == {"total": 4}


def test_assignment_planner_tolerates_braces(two_family_roster):
    reply = "Here {is} the plan:\n" + plan_json(("a", "extraction", "a-small", "generate")) + "\n{end}"
    planner = AssignmentPlanner(lambda p: reply, RouteSelector(two_family_roster), max_attempts=1)
    assert [s.id for s in planner.plan(GOAL)] == ["a"]


# 7. Code evaluation runner


def test_runner_kills_process_group_on_timeout(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "while True:\n    pass\n"
    )
    ok, reason = run_python_function(code, "f", [], timeout_s=2)
    assert not ok and "timed out" in reason
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and _alive(pid):
        time.sleep(0.1)
    assert not _alive(pid)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie no longer runs
        return Path(f"/proc/{pid}/stat").read_text().split(") ")[1][0] != "Z"
    except (OSError, IndexError):
        return True


def test_runner_result_is_not_mixed_with_solution_output():
    code = "import sys\nsys.stdout.write('x' * 200000)\ndef f(a):\n    return a + 1\n"
    assert run_python_function(code, "f", [[[1], 2]]) == (True, "ok")


# 8. Document truncation is stated and recorded


def test_document_truncation_is_stated_and_recorded(two_family_roster):
    doc = {"name": "big.txt", "content": "x" * (DOCUMENT_CONTEXT_CHARS + 50)}
    job = parse_job(
        {
            "name": "d",
            "goal": "Use the document.",
            "documents": [doc],
            "subtasks": [{"id": "s", "task_type": "extraction", "prompt": "Task number 1."}],
        }
    )
    prompt = build_assignment_prompt(job, RouteSelector(two_family_roster), 8)
    assert str(DOCUMENT_CONTEXT_CHARS) in prompt and "full text" not in prompt
    memory = Memory()
    result = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=memory).run(job)
    assert any("big.txt" in n and "truncated" in n for n in result.notes)
    assert [e.data["document"] for e in memory.get_audit(result.run_id) if e.event == "document_truncated"] == [
        "big.txt"
    ]


# 9. Packaged defaults from a zip install


def test_packaged_default_works_from_a_zip(tmp_path, monkeypatch):
    archive = tmp_path / "pkg.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("earnedroute/defaults/policy.yaml", "default: auto\n")
    monkeypatch.setattr(config.resources, "files", lambda pkg: zipfile.Path(archive, "earnedroute/"))
    assert config.packaged_default("policy").read_text(encoding="utf-8") == "default: auto\n"
    assert config.packaged_text("policy") == "default: auto\n"


# 10. Mock review detection


def test_mock_does_not_treat_a_task_mentioning_verdicts_as_review():
    task = "Explain when a reviewer writes VERDICT: PASS and when VERDICT: FAIL."
    reply = MockProvider().complete(CompletionRequest(model="m", prompt=task)).text
    assert not reply.startswith("VERDICT")
    review = MockProvider().complete(CompletionRequest(model="m", prompt=build_review_prompt("t", "o"))).text
    assert review.startswith("VERDICT")


# 11. Escalation after a same-tier failover


def test_escalation_uses_the_route_that_produced_the_failed_output():
    roster = make_roster(
        route("first", "alpha", 1, 0.1, 0.1, ["extraction"], escalate_to="big-first"),
        route("second", "alpha", 1, 0.2, 0.2, ["extraction"], escalate_to="big-second"),
        route("big-first", "alpha", 2, 1, 1, []),
        route("big-second", "alpha", 2, 1, 1, []),
        route("rev", "beta", 1, 0.1, 0.1, ["review"]),
    )
    provider = MockProvider(
        {"first": MockScenario(error_times=100), "second": MockScenario(wrong_answer_when="Task number")}
    )
    memory = Memory()
    result = Orchestrator(roster, {"mock": provider}, memory=memory, sleep=lambda s: None).run(simple_job(1))
    res = result.subtasks[0]
    assert res.escalated_from == "second" and res.route == "big-second"
    assert res.grades.get("second") == "bad" and "first" not in res.grades
    esc = [e for e in memory.get_audit(result.run_id) if e.event == "escalated"]
    assert esc and esc[0].data["from_route"] == "second"


# 13. CLI wording


def test_init_in_current_folder_has_no_cd_dot(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(name, raising=False)
    assert main(["init"]) == 0
    out = capsys.readouterr().out
    assert "cd ." not in out and "Next: earnedroute run job.yaml --mock --yes" in out


def test_roster_check_reports_enabled_and_disabled_counts(tmp_path, capsys):
    path = tmp_path / "roster.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "routes": [
                    route("a", "alpha", 1, 1, 1, ["extraction"]),
                    route("b", "beta", 1, 1, 1, ["review"]),
                    route("c", "beta", 2, 1, 1, [], enabled=False),
                ]
            }
        ),
        encoding="utf-8",
    )
    assert main(["roster", "--check", "--roster", str(path)]) == 0
    assert "3 routes (2 enabled, 1 disabled)" in capsys.readouterr().out
