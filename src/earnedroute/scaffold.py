"""`earnedroute init`: write a working project folder.

The folder gets roster.yaml, policy.yaml, job.yaml, .env.example and a
.gitignore, plus a small workspace job: workspace_job.yaml and a tiny package
under workspace/ with one failing test, for agent workers. Live routes are
enabled only for providers whose key is present in
the environment; key values are never written. With no key the roster is
mock-only and `earnedroute run job.yaml --mock --yes` works at once.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .config import packaged_default
from .providers import LIVE_PROVIDER_ENV, login_problem

SUBSCRIPTION_ROSTER = resources.files("earnedroute").joinpath("defaults", "roster_subscription.yaml")

# Live routes init can enable. Model ids were confirmed with a real call on
# 2026-12-17 and prices read from the vendor pages that day; check both again.
KNOWN_LIVE_ROUTES: dict[str, list[dict[str, Any]]] = {
    "gemini": [
        {
            "name": "gemini-3.5-flash-lite",
            "family": "gemini",
            "tier": 1,
            "pricing": {"input_per_mtok": 0.30, "output_per_mtok": 2.50},
            "default_for": ["extraction", "classification", "review"],
            "use_for": "Extraction and classification from structured documents; reviewer for other families.",
            "avoid": "Long reasoning chains and code that must run first time.",
        },
    ],
    "anthropic": [
        {
            "name": "claude-haiku-5-5",
            "family": "claude",
            "tier": 1,
            "pricing": {"input_per_mtok": 0.10, "output_per_mtok": 0.50},
            "default_for": ["extraction", "classification", "drafting", "coding"],
            "escalate_to": "claude-sonnet-5-5",
            "use_for": "Short drafts, extraction, classification, small well specified functions.",
            "avoid": "Multi-step reasoning over several documents.",
        },
        {
            "name": "claude-sonnet-5-5",
            "family": "claude",
            "tier": 2,
            "pricing": {"input_per_mtok": 2.00, "output_per_mtok": 10.00},
            "default_for": ["reasoning", "drafting", "coding", "review"],
            "escalate_to": "claude-opus-5-5",
            "use_for": "Reasoning over several documents, code, drafts a customer will read.",
            "avoid": "Bulk extraction that a tier 1 route handles.",
        },
        {
            "name": "claude-opus-5-5",
            "family": "claude",
            "tier": 3,
            "pricing": {"input_per_mtok": 4.00, "output_per_mtok": 20.00},
            "default_for": ["reasoning", "coding"],
            "use_for": "Orchestration and the hardest reasoning or coding steps.",
            "avoid": "Routine work; it is the most expensive route here.",
        },
    ],
}

ENV_EXAMPLE = """# Copy to .env (or export in your shell) and fill in the keys you have.
# earnedroute reads keys from the environment only; never commit .env.
ANTHROPIC_API_KEY=
GEMINI_API_KEY=
OPENAI_API_KEY=
# OLLAMA_HOST=http://localhost:11434
# For an OpenAI-compatible endpoint, set the variable named in the route's api_key_env.
"""

GITIGNORE = ".env\n*.db\n*.sqlite*\nearnedroute-runs/\n"

# A small workspace job: a tiny package with one failing test and a goal-only job file.
WORKSPACE_JOB = """# Goal-only workspace job. The orchestrator reads the folder listing, writes a brief,
# and an agent worker fixes the code in a working copy under earnedroute-runs/.
# A reviewer agent from another model family runs the tests itself before the work counts.
# In mock mode the agent turns are placeholders: the run completes, but nothing gets fixed.
name: menu-line-total-fix
goal: >
  The test suite of the menu package fails. Find the bug in the package code, fix it
  without changing the tests, and make python3 -m pytest -q pass.
task_type: coding
workspace: workspace
budget_usd: 0.10
max_iterations: 40
"""

WORKSPACE_FILES = {
    "workspace/menu/__init__.py": '"""Tiny Food & Beverage menu package used by workspace_job.yaml."""\n',
    "workspace/menu/prices.py": (
        '"""Line totals for a menu order."""\n\n\n'
        "def line_total(unit_price: float, quantity: int) -> float:\n"
        '    """Price of one order line: unit price times quantity, rounded to cents."""\n'
        "    return round(unit_price + quantity, 2)\n"
    ),
    "workspace/tests/test_prices.py": (
        "from menu.prices import line_total\n\n\n"
        "def test_line_total_multiplies_price_by_quantity():\n"
        "    assert line_total(2.5, 4) == 10.0\n\n\n"
        "def test_line_total_of_one_item_is_the_unit_price():\n"
        "    assert line_total(3.2, 1) == 3.2\n"
    ),
}

WORKSPACE_COMMAND = "earnedroute run workspace_job.yaml --mock --yes --budget 0.05"


@dataclass
class InitReport:
    directory: Path
    written: list[str] = field(default_factory=list)
    live_enabled: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def subscription_routes(env: Mapping[str, str]) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Routes of the packaged subscription roster whose CLI is signed in, its orchestrator, and notes."""
    data = yaml.safe_load(SUBSCRIPTION_ROSTER.read_text(encoding="utf-8"))
    problems = {p: login_problem(p, env) for p in {r["provider"] for r in data["routes"]}}
    routes = [r for r in data["routes"] if not problems[r["provider"]]]
    notes = [f"subscription routes for {p} left out: {why}" for p, why in sorted(problems.items()) if why]
    return routes, data["orchestrator"], notes


def build_roster(
    env: Mapping[str, str],
    *,
    mock_only: bool = False,
    openai_model: str | None = None,
    ollama_model: str | None = None,
    subscription: bool = False,
    notes: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    data = yaml.safe_load(packaged_default("roster").read_text(encoding="utf-8"))
    routes = [r for r in data["routes"] if r["provider"] == "mock"]
    live: list[dict[str, Any]] = []
    if not mock_only:
        for provider, entries in KNOWN_LIVE_ROUTES.items():
            if env.get(LIVE_PROVIDER_ENV[provider]):
                live += [
                    {**e, "provider": provider, "model_id": e["name"], "pricing": {**e["pricing"], "verified": True}}
                    for e in entries
                ]
        extra = (("openai", openai_model, "gpt"), ("ollama", ollama_model, "local"))
        for provider, model, family in extra:
            if model and env.get(LIVE_PROVIDER_ENV[provider]):
                live.append(
                    {
                        "name": f"{provider}-{model}",
                        "provider": provider,
                        "family": family,
                        "model_id": model,
                        "tier": 1 if provider == "ollama" else 2,
                        "pricing": {"input_per_mtok": 0.0, "output_per_mtok": 0.0, "verified": provider == "ollama"},
                        "default_for": ["extraction", "drafting", "review"],
                        "use_for": "Fill in from your own experience with the model.",
                        "avoid": "Fill in from your own experience with the model.",
                    }
                )
    preferred = None
    if subscription and not mock_only:
        sub, preferred, sub_notes = subscription_routes(env)
        live += sub
        if notes is not None:
            notes += sub_notes
    names = {r["name"] for r in live}
    for r in live:  # drop escalation targets that were not enabled
        if r.get("escalate_to") and r["escalate_to"] not in names:
            del r["escalate_to"]
    orchestrator = data["orchestrator"]
    if preferred in names:
        orchestrator = preferred
    elif live:
        orchestrator = max(live, key=lambda r: (r["tier"], r["pricing"]["output_per_mtok"]))["name"]
    return {"orchestrator": orchestrator, "routes": routes + live}, [r["name"] for r in live]


HEADER = """# Role roster written by `earnedroute init`. Edit freely, then run `earnedroute roster --check`.
# tier: 1 is the cheapest. use_for and avoid are read by the orchestrator model; they are your
# starting assumptions, and the outcome ledger corrects routing from verified results.
# Mock routes run without keys (--mock). Live routes use keys from the environment only.
# The orchestrator route is used for goal-only jobs; in mock mode the strongest mock route stands in.
"""


def init_project(
    directory: str | Path,
    *,
    env: Mapping[str, str],
    force: bool = False,
    mock_only: bool = False,
    openai_model: str | None = None,
    ollama_model: str | None = None,
    subscription: bool = False,
) -> InitReport:
    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    report = InitReport(target)
    roster, report.live_enabled = build_roster(
        env,
        mock_only=mock_only,
        openai_model=openai_model,
        ollama_model=ollama_model,
        subscription=subscription,
        notes=report.notes,
    )
    files = {
        "roster.yaml": HEADER + "\n" + yaml.safe_dump(roster, sort_keys=False, width=110),
        "policy.yaml": packaged_default("policy").read_text(encoding="utf-8"),
        "job.yaml": packaged_default("sample_job").read_text(encoding="utf-8"),
        ".env.example": ENV_EXAMPLE,
        ".gitignore": GITIGNORE,
        "workspace_job.yaml": WORKSPACE_JOB,
        **WORKSPACE_FILES,
    }
    for name, text in files.items():
        path = target / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not force:
            report.notes.append(f"kept existing {name} (use --force to overwrite)")
            continue
        path.write_text(text, encoding="utf-8")
        report.written.append(name)
    families = {r["family"] for r in roster["routes"] if r["provider"] != "mock"}
    if report.live_enabled and len(families) < 2:
        report.notes.append(
            "all live routes are one family, so live output cannot be cross-family reviewed; "
            "add a key or route from another family"
        )
    for provider, flag in (("openai", openai_model), ("ollama", ollama_model)):
        if env.get(LIVE_PROVIDER_ENV[provider]) and not flag and not mock_only:
            report.notes.append(f"{LIVE_PROVIDER_ENV[provider]} is set; pass --{provider}-model ID to add a route")
    return report
