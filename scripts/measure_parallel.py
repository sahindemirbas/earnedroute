"""Wall time of a job of independent subtasks with max_workers 1 and 4, on the mock provider.

Each mock call waits a fixed simulated latency, so the figures show how much of that waiting the parallel
scheduler overlaps. They say nothing about live providers, whose latency, rate limits and costs differ.

    PYTHONPATH=src python scripts/measure_parallel.py [--subtasks 8] [--latency 0.2]
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path

from earnedroute.approval import Policy, approve_all
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, Subtask
from earnedroute.providers.mock import MockProvider
from earnedroute.roster import load_roster

ROOT = Path(__file__).resolve().parent.parent


def measure(workers: int, subtasks: int, latency: float) -> tuple[float, str, int]:
    roster = load_roster(ROOT / "config" / "roster.yaml")
    provider = MockProvider(latency_s=latency)
    providers = {name: provider for name in {r.provider for r in roster.routes}}
    policy = Policy.from_dict({"actions": {"generate": "auto"}, "parallel": {"max_workers": workers}})
    job = Job(
        name="independent",
        goal="",
        subtasks=tuple(Subtask(f"s{i}", f"Note number {i}.", "extraction") for i in range(subtasks)),
    )
    with Memory() as memory:
        orch = Orchestrator(roster, providers, memory=memory, policy=policy, approval=approve_all)
        start = time.perf_counter()
        result = orch.run(job)
        return time.perf_counter() - start, result.status, len(provider.calls)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--subtasks", type=int, default=8)
    parser.add_argument("--latency", type=float, default=0.2, help="simulated seconds per mock call")
    args = parser.parse_args()
    print(f"{args.subtasks} independent subtasks, simulated latency {args.latency}s per mock call")
    for workers in (1, 4):
        wall, status, calls = measure(workers, args.subtasks, args.latency)
        print(f"max_workers {workers}: {wall:.2f}s wall, {calls} mock calls, status {status}")


if __name__ == "__main__":
    main()
