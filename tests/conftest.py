from __future__ import annotations

from pathlib import Path

import pytest

from earnedroute.planner import Job, Subtask
from earnedroute.roster import Roster, parse_roster

ROOT = Path(__file__).resolve().parents[1]
ROSTER_YAML = ROOT / "config" / "roster.yaml"
LIVE_ROSTER_YAML = ROOT / "evals" / "roster_live.yaml"
POLICY_YAML = ROOT / "config" / "policy.yaml"
SAMPLE_JOB = ROOT / "examples" / "sample_job.yaml"
GOAL_JOB = ROOT / "examples" / "goal_only_job.yaml"


def route(name, family, tier, price_in, price_out, default_for=(), **extra) -> dict:
    return {
        "name": name,
        "provider": extra.pop("provider", "mock"),
        "family": family,
        "tier": tier,
        "pricing": {"input_per_mtok": price_in, "output_per_mtok": price_out},
        "default_for": list(default_for),
        "use_for": f"{name} use",
        "avoid": f"{name} avoid",
        **extra,
    }


def make_roster(*routes, orchestrator=None) -> Roster:
    data = {"routes": list(routes)}
    if orchestrator:
        data["orchestrator"] = orchestrator
    return parse_roster(data)


@pytest.fixture
def two_family_roster() -> Roster:
    return make_roster(
        route(
            "a-small",
            "alpha",
            1,
            0.2,
            0.8,
            ["extraction", "classification", "drafting", "coding"],
            escalate_to="a-large",
        ),
        route("b-small", "beta", 1, 0.25, 1.0, ["extraction", "review"]),
        route("b-large", "beta", 2, 2.5, 10.0, ["reasoning", "coding", "review"]),
        route("a-large", "alpha", 2, 3.0, 12.0, ["reasoning", "drafting", "coding", "review"]),
        orchestrator="a-large",
    )


def simple_job(n: int = 3, chain: bool = False, task_type: str = "extraction", **kwargs) -> Job:
    subtasks = []
    for i in range(n):
        deps = (f"s{i - 1}",) if chain and i else ()
        subtasks.append(
            Subtask(id=f"s{i}", prompt=f"Task number {i}", task_type=task_type, depends_on=deps, max_tokens=100)
        )
    return Job(name="test-job", goal="", subtasks=tuple(subtasks), **kwargs)
