"""Role detail: plan verifier, risk-triggered review depth, effort per role and the security reviewer."""

from __future__ import annotations

import dataclasses

import pytest

from earnedroute.approval import PolicyError, approve_all, load_policy
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, JobError, Subtask, parse_job
from earnedroute.providers import MockProvider, MockScenario, final_turn, tool_turn
from earnedroute.providers.anthropic import AnthropicProvider
from earnedroute.providers.base import CompletionRequest
from earnedroute.providers.gemini import GeminiProvider
from earnedroute.providers.mock import verdict_turn
from earnedroute.providers.ollama import OllamaProvider
from earnedroute.providers.openai import OpenAICompatibleProvider, OpenAIProvider
from earnedroute.roles import (
    PLAN_VERIFY_OPENING_LINE,
    SECURITY_REVIEW_OPENING_LINE,
    RiskPolicy,
    RolesPolicy,
    assess_risk,
    mentioned_paths,
    parse_plan_verdict,
)
from earnedroute.roster import RosterError, parse_roster

from .conftest import POLICY_YAML, make_roster, route

POLICY = load_policy(POLICY_YAML)
GOAL = Job(name="g", goal="Summarise a supplier delivery and draft a note.", subtasks=())


def policy_with(**roles):
    return dataclasses.replace(POLICY, roles=RolesPolicy.from_dict(roles))


def orch(roster, scenarios=None, policy=POLICY, provider=None, **kwargs):
    provider = provider or MockProvider(scenarios or {})
    return Orchestrator(roster, {"mock": provider}, memory=Memory(), policy=policy, approval=approve_all,
                        sleep=lambda s: None, **kwargs), provider


def trail(o, run_id):
    return o.memory.get_audit(run_id)


def events(o, run_id, name):
    return [e for e in trail(o, run_id) if e.event == name]


def one_job(**fields):
    return Job(name="j", goal="", subtasks=(Subtask(id="s0", prompt="Extract the delivery date.",
                                                    task_type="extraction", max_tokens=200, **fields),))


def prompts(provider, opening):
    return [c for c in provider.calls if c.prompt.startswith(opening)]


# defaults

def test_shipped_policy_switches_everything_off():
    roles = POLICY.roles
    assert roles.effort == {} and roles.plan_verifier.enabled is False and roles.risk.configured is False
    assert {roles.risk.depth(level) for level in ("low", "medium", "high")} == {"review"}


def test_default_run_sends_no_effort_and_no_extra_reviews(two_family_roster):
    o, provider = orch(two_family_roster)
    result = o.run(GOAL, run_id="r")
    assert result.status == "completed"
    assert all(c.effort is None for c in provider.calls)
    assert not prompts(provider, PLAN_VERIFY_OPENING_LINE) and not prompts(provider, SECURITY_REVIEW_OPENING_LINE)
    assert result.plan_verification == []
    assert all(r.risk == "medium" and r.review_depth == "review" for r in result.subtasks)


# plan verifier

def test_plan_verifier_ready_uses_other_family(two_family_roster):
    o, provider = orch(two_family_roster, policy=policy_with(plan_verifier=True))
    result = o.run(GOAL, run_id="r")
    assert result.status == "completed"
    verdicts = events(o, "r", "plan_verdict")
    assert [v.data["verdict"] for v in verdicts] == ["ready"]
    assert verdicts[0].data["verifier"] == "b-small"  # orchestrator a-large is family alpha
    assert verdicts[0].data["verifier_family"] != verdicts[0].data["orchestrator_family"]
    assert [c.model for c in prompts(provider, PLAN_VERIFY_OPENING_LINE)] == ["b-small"]
    assert result.plan_verification[0]["status"] == "ready"
    assert any(e.event == "plan_proposed" for e in trail(o, "r"))
    assert result.planning.cost_usd > 0 and result.spent_usd >= result.planning.cost_usd


def test_plan_revise_then_ready(two_family_roster):
    scenarios = {"b-small": MockScenario(plan_verdicts=("PLAN: REVISE\nAdd a check step.",))}
    o, provider = orch(two_family_roster, scenarios, policy=policy_with(plan_verifier=True))
    result = o.run(GOAL, run_id="r")
    assert result.status == "completed"
    assert [p["status"] for p in result.plan_verification] == ["revise", "ready"]
    planning_calls = [c for c in provider.calls if c.model == "a-large" and "Add a check step." in c.prompt]
    assert len(planning_calls) == 1  # the revision request carries the verifier's notes
    assert any(e.event == "plan_revised" for e in trail(o, "r"))


def test_plan_still_revise_proceeds_by_default(two_family_roster):
    scenarios = {"b-small": MockScenario(plan_verdicts=("PLAN: REVISE\nNo.", "PLAN: REVISE\nStill no."))}
    o, _ = orch(two_family_roster, scenarios, policy=policy_with(plan_verifier={"enabled": True}))
    result = o.run(GOAL, run_id="r")
    assert result.status == "completed" and result.subtasks
    assert any("still asks for changes" in n for n in result.notes)
    assert events(o, "r", "plan_not_ready")[0].data["action"] == "proceed"


def test_plan_still_revise_stops_when_policy_says_so(two_family_roster):
    scenarios = {"b-small": MockScenario(plan_verdicts=("PLAN: REVISE\nNo.", "Unclear reply"))}
    o, provider = orch(two_family_roster, scenarios,
                       policy=policy_with(plan_verifier={"enabled": True, "on_revise": "stop"}))
    result = o.run(GOAL, run_id="r")
    assert result.status == "failed" and result.stop_reason == "plan_not_ready"
    assert result.subtasks == [] or all(r.status == "pending" for r in result.subtasks)
    assert result.planning.status == "failed"
    assert not [c for c in provider.calls if c.prompt.startswith("Task")]


def test_plan_verifier_route_from_roster_roles():
    roster = make_roster(
        route("a-small", "alpha", 1, 0.2, 0.8, ["extraction", "drafting"]),
        route("b-small", "beta", 1, 0.2, 0.8, ["review"]),
        route("c-mid", "gamma", 2, 1.0, 4.0, []),
        orchestrator="a-small",
    )
    roster = dataclasses.replace(roster, roles={"plan_verifier": "c-mid"})
    o, provider = orch(roster, policy=policy_with(plan_verifier=True))
    o.run(GOAL, run_id="r")
    assert [c.model for c in prompts(provider, PLAN_VERIFY_OPENING_LINE)] == ["c-mid"]


def test_declared_jobs_are_not_plan_verified(two_family_roster):
    o, provider = orch(two_family_roster, policy=policy_with(plan_verifier=True))
    o.run(one_job(), run_id="r")
    assert not prompts(provider, PLAN_VERIFY_OPENING_LINE)


def test_parse_plan_verdict():
    assert parse_plan_verdict("PLAN: READY\nfine").ready
    v = parse_plan_verdict("**PLAN: revise** - step 2 is missing")
    assert not v.ready and "step 2" in v.notes and v.parsed
    assert not parse_plan_verdict("looks good").parsed


# risk

def test_assess_risk_sources_in_order():
    policy = RiskPolicy.from_dict({"high_paths": ["auth/*", "*secret*", "migrations"]})
    common = {"from_orchestrator": False, "security": None, "action": "generate", "workspace": True,
              "policy": policy}
    declared = assess_risk(declared="low", needs_approval=True, texts=["edit auth/login.py"], **common)
    assert (declared.level, declared.source, declared.security) == ("low", "declared", True)
    action = assess_risk(declared=None, needs_approval=True, texts=["x"], **common)
    assert (action.level, action.source, action.security) == ("high", "rule_action", False)
    paths = assess_risk(declared=None, needs_approval=False, texts=["update db/migrations/0003.sql"], **common)
    assert (paths.level, paths.source, paths.security) == ("high", "rule_paths", True)
    plain = assess_risk(declared=None, needs_approval=False, texts=["edit docs/index.md"], **common)
    assert (plain.level, plain.source, plain.security) == ("medium", "default", False)
    not_ws = assess_risk(declared=None, needs_approval=False, texts=["auth/login.py"],
                         **{**common, "workspace": False})
    assert not_ws.source == "default"
    opted_out = assess_risk(declared=None, needs_approval=False, texts=["auth/x.py"],
                            **{**common, "security": False})
    assert opted_out.level == "high" and opted_out.security is False


def test_mentioned_paths():
    assert mentioned_paths("Fix src/app/auth.py and config.yaml, see notes.") == ["src/app/auth.py", "config.yaml"]


def test_low_risk_checks_only_skips_model_review(two_family_roster):
    policy = policy_with(risk={"review": {"low": "checks"}})
    o, provider = orch(two_family_roster, policy=policy)
    result = o.run(one_job(risk="low"), run_id="r")
    res = result.subtasks[0]
    assert (res.risk, res.risk_source, res.review_depth, res.review_status) == ("low", "declared", "checks",
                                                                               "checks_only")
    assert res.status == "unreviewed"
    assert [c.model for c in provider.calls] == ["a-small"]
    assessed = events(o, "r", "risk_assessed")[0].data
    assert assessed["risk"] == "low" and assessed["reason"] == "set in the job file"


def test_low_risk_with_passing_check_is_done(two_family_roster):
    o, provider = orch(two_family_roster, policy=policy_with(risk={"review": {"low": "checks"}}),
                       checks={"nonempty": lambda text: None if text.strip() else "empty"})
    result = o.run(one_job(risk="low", checks=("nonempty",)), run_id="r")
    assert result.subtasks[0].status == "done" and len(provider.calls) == 1


def test_high_risk_thorough_uses_strongest_reviewer(two_family_roster):
    o, provider = orch(two_family_roster, policy=policy_with(risk={"review": {"high": "thorough"}}))
    res = o.run(one_job(risk="high"), run_id="r").subtasks[0]
    assert res.reviewer == "b-large" and res.review_depth == "thorough"
    medium = orch(two_family_roster, policy=policy_with(risk={"review": {"high": "thorough"}}))[0]
    assert medium.run(one_job(), run_id="m").subtasks[0].reviewer == "b-small"


def test_orchestrator_can_set_risk(two_family_roster):
    plan = ('{"subtasks": [{"id": "s1", "task_type": "extraction", "route": "a-small", "brief": "Extract it.", '
            '"reason": "cheap", "depends_on": [], "risk": "low", "security": false}]}')
    o, provider = orch(two_family_roster, {"a-large": MockScenario(plan_reply=plan)},
                       policy=policy_with(risk={"default": "medium"}))
    res = o.run(GOAL, run_id="r").subtasks[0]
    assert (res.risk, res.risk_source) == ("low", "orchestrator")
    assert "risk ('low', 'medium' or 'high'" in provider.calls[0].prompt


def test_job_yaml_risk_and_security_fields():
    job = parse_job({"name": "j", "subtasks": [{"id": "a", "task_type": "extraction", "prompt": "p",
                                                "risk": "high", "security": True}]})
    assert (job.subtasks[0].risk, job.subtasks[0].security) == ("high", True)
    with pytest.raises(JobError, match="risk must be one of"):
        parse_job({"name": "j", "subtasks": [{"id": "a", "task_type": "extraction", "prompt": "p", "risk": "x"}]})
    with pytest.raises(JobError, match="security must be true or false"):
        parse_job({"name": "j", "subtasks": [{"id": "a", "task_type": "extraction", "prompt": "p",
                                              "security": "yes"}]})


def test_policy_validation():
    with pytest.raises(PolicyError, match="unknown role 'boss'"):
        load_policy_from({"effort": {"boss": "high"}})
    with pytest.raises(PolicyError, match="effort.worker must be one of"):
        load_policy_from({"effort": {"worker": "extreme"}})
    with pytest.raises(PolicyError, match="on_revise"):
        load_policy_from({"plan_verifier": {"on_revise": "maybe"}})
    with pytest.raises(PolicyError, match="'risk.review.high' must be one of"):
        load_policy_from({"risk": {"review": {"high": "deep"}}})


def load_policy_from(extra):
    from earnedroute.approval import Policy

    return Policy.from_dict({"default": "auto", "actions": {}, **extra})


def test_roster_roles_and_effort_validation():
    base = [route("a", "alpha", 1, 1, 1, ["extraction"], effort="high"),
            route("b", "beta", 1, 1, 1, ["review"], effort={"reviewer": "low"})]
    roster = parse_roster({"routes": base, "roles": {"security_reviewer": "b"}})
    assert roster.roles == {"security_reviewer": "b"}
    assert roster.get("a").effort["worker"] == "high" and roster.get("b").effort == {"reviewer": "low"}
    with pytest.raises(RosterError) as err:
        parse_roster({"routes": [route("a", "alpha", 1, 1, 1, ["extraction"], effort="huge")],
                      "roles": {"plan_verifier": "zz", "boss": "a"}})
    message = str(err.value)
    assert "effort" in message and "unknown route 'zz'" in message and "unknown role 'boss'" in message


# effort

def test_effort_per_role_with_route_override():
    roster = make_roster(
        route("a-small", "alpha", 1, 0.2, 0.8, ["extraction"], effort={"worker": "low"}),
        route("b-small", "beta", 1, 0.25, 1.0, ["review"]),
    )
    o, provider = orch(roster, policy=policy_with(effort={"worker": "high", "reviewer": "medium"}))
    o.run(one_job(), run_id="r")
    by_model = {c.model: c.effort for c in provider.calls}
    assert by_model == {"a-small": "low", "b-small": "medium"}


PLAIN = CompletionRequest(model="m", prompt="Hi", max_tokens=50)
EFFORT = dataclasses.replace(PLAIN, effort="high")


@pytest.mark.parametrize("provider, path", [
    (AnthropicProvider(api_key="k"), ("output_config", "effort")),
    (OpenAIProvider(api_key="k"), ("reasoning_effort",)),
    (OpenAICompatibleProvider(api_key="k", base_url="http://localhost:1/v1"), ("reasoning_effort",)),
    (GeminiProvider(api_key="k"), ("generationConfig", "thinkingConfig", "thinkingLevel")),
    (OllamaProvider(), ("think",)),
])
def test_effort_mapping_and_unchanged_without_effort(provider, path):
    plain, with_effort = provider.build_payload(PLAIN), provider.build_payload(EFFORT)
    value = with_effort
    for key in path:
        value = value[key]
    assert value == "high"
    # Removing the effort key gives back exactly today's request.
    parents = [with_effort]
    for key in path[:-1]:
        parents.append(parents[-1][key])
    for depth in range(len(path) - 1, -1, -1):  # drop the key, then any mapping it leaves empty
        parents[depth].pop(path[depth])
        if depth and parents[depth]:
            break
    assert with_effort == plain
    assert "effort" not in str(plain) and "think" not in str(plain)


# security reviewer

def test_security_rejection_revises_then_passes(two_family_roster):
    o, provider = orch(two_family_roster, {"b-large": MockScenario(security_fail_times=1)})
    res = o.run(one_job(security=True), run_id="r").subtasks[0]
    assert (res.status, res.security_status, res.security_reviewer) == ("done", "passed", "b-large")
    assert res.grades == {"a-small": "ok"} and res.reviewer == "b-small"
    verdicts = [e.data["verdict"] for e in events(o, "r", "security_review")]
    assert verdicts == ["failed", "passed"]
    revision = [e for e in trail(o, "r") if e.event == "revision"][0]
    assert revision.data["notes"].startswith("Security review:")
    assert len(prompts(provider, SECURITY_REVIEW_OPENING_LINE)) == 2


def test_security_rejection_escalates(two_family_roster):
    o, _ = orch(two_family_roster, {"a-small": MockScenario(insecure_when="delivery date")})
    res = o.run(one_job(security=True), run_id="r").subtasks[0]
    assert res.escalated_from == "a-small" and res.route == "a-large" and res.status == "done"
    assert res.grades == {"a-small": "bad", "a-large": "good"}


def test_security_reviewer_from_roster_role_and_not_same_family(two_family_roster):
    roster = dataclasses.replace(two_family_roster, roles={"security_reviewer": "a-large"})
    o, provider = orch(roster)
    res = o.run(one_job(security=True), run_id="r").subtasks[0]
    # a-large is the producer's family: no self-review, the work stays unreviewed.
    assert res.security_status == "no_route" and res.status == "unreviewed"
    roster = dataclasses.replace(two_family_roster, roles={"security_reviewer": "b-small"})
    o, provider = orch(roster)
    res = o.run(one_job(security=True), run_id="r").subtasks[0]
    assert res.security_reviewer == "b-small" and res.status == "done"


def test_no_security_review_when_not_relevant(two_family_roster):
    o, provider = orch(two_family_roster)
    res = o.run(one_job(), run_id="r").subtasks[0]
    assert res.security_status == "not_run" and not prompts(provider, SECURITY_REVIEW_OPENING_LINE)


def test_workspace_high_path_raises_risk_and_runs_security_review(two_family_roster, tmp_path):
    ws = tmp_path / "ws"
    (ws / "auth").mkdir(parents=True)
    (ws / "auth" / "tokens.py").write_text("TOKEN_TTL = 0\n")
    fix = ("write_file", {"path": "auth/tokens.py", "content": "TOKEN_TTL = 3600\n"})
    review = (tool_turn(("read_file", {"path": "auth/tokens.py"})), verdict_turn())
    scenarios = {"a-small": MockScenario(agent_script=(tool_turn(fix), final_turn("Set the TTL."))),
                 "b-small": MockScenario(review_script=review), "b-large": MockScenario(review_script=review)}
    policy = policy_with(risk={"high_paths": ["auth/*"], "review": {"high": "thorough"}})
    policy = dataclasses.replace(policy, review=dataclasses.replace(policy.review, require_receipt=False))
    o, provider = orch(two_family_roster, scenarios, policy=policy, runs_dir=tmp_path / "runs")
    job = Job(name="ws", goal="Set a token lifetime of one hour.", task_type="coding")
    result = o.run(job, workspace=ws, run_id="r")
    res = result.subtasks[0]
    assert (res.risk, res.risk_source, res.security) == ("high", "rule_paths", True)
    assert any(e.event == "risk_raised" for e in trail(o, "r"))
    sec = prompts(provider, SECURITY_REVIEW_OPENING_LINE)
    assert sec and "TOKEN_TTL = 3600" in sec[0].prompt
    assert res.security_status == "passed"
