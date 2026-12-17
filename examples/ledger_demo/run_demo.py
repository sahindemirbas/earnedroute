"""Ledger demo: a cheap route that keeps failing review on coding gets demoted for coding only.

    python examples/ledger_demo/run_demo.py

Mock mode only, deterministic, no API keys. The same small job runs four
times against one SQLite ledger. A scripted mock scenario makes the cheap
route mock-small-a answer wrong whenever a brief asks for a Python function.
The cross-family reviewer rejects it, the fix round fails too, the subtask is
graded bad for mock-small-a and escalated to a stronger route. After three bad
outcomes in its last four on coding, the ledger rule demotes mock-small-a for
coding. The fourth run sends coding to another route, while mock-small-a
keeps extraction and drafting.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from earnedroute.approval import approve_all, load_policy  # noqa: E402
from earnedroute.cli import format_roster  # noqa: E402
from earnedroute.ledger import Ledger, format_ledger  # noqa: E402
from earnedroute.memory import Memory  # noqa: E402
from earnedroute.orchestrator import Orchestrator  # noqa: E402
from earnedroute.planner import load_job  # noqa: E402
from earnedroute.providers.mock import MockProvider, MockScenario  # noqa: E402
from earnedroute.roster import load_roster  # noqa: E402

CHEAP_ROUTE = "mock-small-a"
SCENARIO = {CHEAP_ROUTE: MockScenario(wrong_answer_when="Python function")}


def describe(result) -> str:
    parts = []
    for res in result.subtasks:
        grades = ", ".join(f"{route} {grade}" for route, grade in res.grades.items())
        parts.append(f"{res.subtask_id}: {grades or res.status}")
    return "; ".join(parts)


def run(db: str, runs: int) -> int:
    roster = load_roster(ROOT / "config" / "roster.yaml")
    policy = load_policy(ROOT / "config" / "policy.yaml")
    job = load_job(HERE / "job.yaml")
    with Memory(db) as memory:
        ledger = Ledger(memory)
        ledger.reset()
        mock_only = type(roster)(roster.task_types, tuple(r for r in roster.routes if r.provider == "mock"),
                                 roster.orchestrator)
        print("Roster before (mock routes):")
        print(format_roster(mock_only, ledger.demotions()))
        print()
        for n in range(1, runs + 1):
            orch = Orchestrator(roster, {"mock": MockProvider(SCENARIO)}, memory=memory, policy=policy,
                                approval=approve_all)
            result = orch.run(job, run_id=f"ledger-demo-{n}")
            print(f"Run {n}: {result.status}, {result.iterations} calls, "
                  f"{result.spent_usd:.6f} USD (simulated)")
            print(f"  {describe(result)}")
            for item in result.demoted:
                print(f"  ledger rule triggered: {item} demoted")
        print()
        print("Ledger after:")
        print(format_ledger(ledger))
        print()
        print("Roster after (mock routes):")
        print(format_roster(mock_only, ledger.demotions()))
        demoted = ledger.demotions().get(CHEAP_ROUTE, set())
    print()
    print(f"{CHEAP_ROUTE} is demoted for: {', '.join(sorted(demoted)) or 'nothing'}; it keeps its other task types.")
    print("All outputs, grades and costs above are simulated by the mock provider.")
    return 0 if demoted == {"coding"} else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=4)
    parser.add_argument("--db", help="SQLite file for the ledger (default: a temporary file)")
    args = parser.parse_args(argv)
    if args.db:
        return run(args.db, args.runs)
    with tempfile.TemporaryDirectory() as tmp:
        return run(str(Path(tmp) / "ledger_demo.db"), args.runs)


if __name__ == "__main__":
    raise SystemExit(main())
