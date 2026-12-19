"""Use earnedroute as a library: load a roster, build an orchestrator, run a job, read the ledger.

    python examples/library_usage.py

Mock mode, no keys. Swap `mock=True` for `mock=False` and a roster with live
routes to call real providers (keys come from the environment).
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from earnedroute import Ledger, Memory, Orchestrator, approve_all, load_policy, load_roster, parse_job
from earnedroute.config import find_config
from earnedroute.providers import build_providers

JOB = {
    "name": "library-example",
    "goal": "Check one delivery line and write a short note.",
    "budget_usd": 0.05,
    "subtasks": [
        {
            "id": "extract",
            "task_type": "extraction",
            "prompt": "Extract product, quantity and unit price from: 'FB-1042 oat milk 1L, 24 units at 1.35'.",
        },
        {
            "id": "note",
            "task_type": "drafting",
            "depends_on": ["extract"],
            "prompt": "Write two sentences for the store manager about this delivery.",
        },
    ],
}


def main(db_path: str | None = None) -> dict:
    roster = load_roster(find_config("roster"))  # ./roster.yaml, ./config/roster.yaml or the packaged default
    policy = load_policy(find_config("policy"))
    providers, _skipped = build_providers(roster, mock=True)
    with Memory(db_path or ":memory:") as memory:
        orchestrator = Orchestrator(roster, providers, memory=memory, policy=policy, approval=approve_all)
        result = orchestrator.run(parse_job(JOB))
        for sub in result.subtasks:
            print(f"{sub.subtask_id}: {sub.status} on {sub.route}, reviewed by {sub.reviewer}")
        ledger = {(row.route, row.task_type): (row.good, row.ok, row.bad) for row in Ledger(memory).rows()}
    print(f"status {result.status}, spent {result.spent_usd:.6f} USD")
    print(f"ledger (good, ok, bad): {ledger}")
    return {"status": result.status, "ledger": ledger}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        main(str(Path(tmp) / "example.db"))
