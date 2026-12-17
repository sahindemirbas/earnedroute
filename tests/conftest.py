from __future__ import annotations

from pathlib import Path

import pytest

from earnedroute.matrix import ModelMatrix, parse_matrix
from earnedroute.planner import Job, Subtask

ROOT = Path(__file__).resolve().parents[1]
MODELS_YAML = ROOT / "config" / "models.yaml"
POLICY_YAML = ROOT / "config" / "policy.yaml"
SAMPLE_JOB = ROOT / "examples" / "sample_job.yaml"

CAPS = ["extraction", "reasoning", "drafting", "review", "planning"]


def model(name, family, price_in, price_out, **scores):
    base = {c: 0.0 for c in CAPS}
    base.update(scores)
    return {
        "name": name,
        "provider": "mock",
        "family": family,
        "pricing": {"input_per_mtok": price_in, "output_per_mtok": price_out},
        "scores": base,
    }


def make_matrix(*models) -> ModelMatrix:
    return parse_matrix({"capabilities": CAPS, "models": list(models)})


@pytest.fixture
def two_family_matrix() -> ModelMatrix:
    return make_matrix(
        model("a-small", "alpha", 0.2, 0.8, extraction=0.8, drafting=0.7, review=0.7, reasoning=0.5),
        model("a-large", "alpha", 3.0, 12.0, extraction=0.9, drafting=0.9, review=0.9, reasoning=0.9,
              planning=0.9),
        model("b-small", "beta", 0.25, 1.0, extraction=0.75, drafting=0.7, review=0.7, reasoning=0.55),
        model("b-large", "beta", 2.5, 10.0, extraction=0.9, drafting=0.85, review=0.9, reasoning=0.88,
              planning=0.85),
    )


def simple_job(n: int = 3, chain: bool = False, **kwargs) -> Job:
    subtasks = []
    for i in range(n):
        deps = (f"s{i - 1}",) if chain and i else ()
        subtasks.append(
            Subtask(id=f"s{i}", prompt=f"Task number {i}", capability="extraction",
                    difficulty="low", depends_on=deps, max_tokens=100)
        )
    return Job(name="test-job", goal="", subtasks=tuple(subtasks), **kwargs)


GOAL_JOB = ROOT / "examples" / "goal_only_job.yaml"
