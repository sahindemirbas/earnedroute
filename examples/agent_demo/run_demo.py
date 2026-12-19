"""Agent demo: a cheap agent's wrong fix is caught by a reviewer agent that runs the tests itself.

    python examples/agent_demo/run_demo.py

No API keys. The model turns are scripted (mock provider); everything else is
real: the agents edit real files in a working copy of examples/agent_demo/workspace,
and the reviewer agent runs the real test suite with pytest in its own throwaway
copy. The flow:

1. The orchestrator (mock-large-a) reads the folder listing and writes a brief.
2. The cheap coding route (mock-small-a) makes a plausible but wrong fix and
   reports success.
3. The reviewer agent (mock-small-b, another family) runs pytest, sees the
   failure and rejects the work with the evidence. It checks the criterion
   'no file under tests/ was changed' against the file changes the orchestrator
   detected by comparing the folder before and after.
4. The revision fails again, so the subtask escalates to mock-large-a, which
   fixes the bug. The reviewer runs the tests again and passes it.
5. The ledger records bad for mock-small-a and good for mock-large-a on coding.

Your folder is not changed: the run works on a copy in a temporary folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from earnedroute.approval import approve_all, load_policy  # noqa: E402
from earnedroute.cli import format_run_summary, print_run_event  # noqa: E402
from earnedroute.ledger import Ledger, format_ledger  # noqa: E402
from earnedroute.memory import Memory  # noqa: E402
from earnedroute.orchestrator import Orchestrator  # noqa: E402
from earnedroute.planner import load_job  # noqa: E402
from earnedroute.providers.mock import MockProvider, MockScenario, final_turn, tool_turn, verdict_turn  # noqa: E402
from earnedroute.roster import load_roster  # noqa: E402

TESTS = ("run_command", {"command": "python3 -m pytest -q -p no:cacheprovider"})
READ = ("read_file", {"path": "pantry/invoice.py"})
PLAN = {
    "subtasks": [
        {
            "id": "fix_invoice",
            "task_type": "coding",
            "route": "mock-small-a",
            "mode": "agent",
            "reason": "cheapest route that takes coding; the reviewer will check the tests",
            "depends_on": [],
            "brief": {
                "goal": "Fix the bug in the pantry package that makes the test suite fail, without changing the tests.",
                "context": "pantry/invoice.py computes invoice totals; tests/test_pantry.py holds the tests.",
                "done_criteria": ["python3 -m pytest -q exits 0", "no file under tests/ was changed"],
            },
        }
    ]
}
REVIEW = (tool_turn(READ), tool_turn(TESTS), verdict_turn())
SCENARIOS = {
    "mock-large-a": MockScenario(
        plan_reply=json.dumps(PLAN),
        agent_script=(
            tool_turn(READ),
            tool_turn(
                (
                    "replace_in_file",
                    {
                        "path": "pantry/invoice.py",
                        "old_text": "subtotal - discount_pct",
                        "new_text": "subtotal * (1 - discount_pct / 100)",
                    },
                )
            ),
            # The escalated route inherits the workspace, so it also undoes the earlier wrong rounding edit.
            tool_turn(
                (
                    "replace_in_file",
                    {"path": "pantry/invoice.py", "old_text": "(1 + VAT_RATE), 1)", "new_text": "(1 + VAT_RATE), 2)"},
                )
            ),
            tool_turn(TESTS),
            final_turn("discount_pct is a percentage; the discount now divides it by 100. Tests pass."),
        ),
    ),
    "mock-small-a": MockScenario(
        agent_script=(
            tool_turn(READ),
            tool_turn(
                (
                    "replace_in_file",
                    {"path": "pantry/invoice.py", "old_text": "(1 + VAT_RATE), 2)", "new_text": "(1 + VAT_RATE), 1)"},
                )
            ),
            final_turn("The total was off by a rounding step; rounded to one decimal. All tests pass now."),
        ),
        revision_script=(
            tool_turn(
                (
                    "replace_in_file",
                    {
                        "path": "pantry/invoice.py",
                        "old_text": "subtotal - subtotal * discount_pct",
                        "new_text": "subtotal - discount_pct",
                    },
                )
            ),
            final_turn("The discount was applied twice; it is now subtracted once. Fixed."),
        ),
    ),
    "mock-small-b": MockScenario(review_script=REVIEW),
    "mock-large-b": MockScenario(review_script=REVIEW),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-id", default="agentdemo01")
    args = parser.parse_args(argv)
    # Commands run with the same Python environment as this script, so pytest is found.
    os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
    roster = load_roster(ROOT / "config" / "roster.yaml")
    policy = load_policy(ROOT / "config" / "policy.yaml")
    job = load_job(HERE / "job.yaml")
    print("Agent demo (mock mode): the model turns are simulated and scripted; the file edits, the pytest")
    print("runs and their results are real. Your folder examples/agent_demo/workspace is not changed.")
    print()
    with tempfile.TemporaryDirectory() as tmp, Memory() as memory:
        orch = Orchestrator(
            roster,
            {"mock": MockProvider(SCENARIOS)},
            memory=memory,
            policy=policy,
            approval=approve_all,
            sleep=lambda s: None,
            runs_dir=Path(tmp),
            on_event=print_run_event,
        )
        result = orch.run(job, run_id=args.run_id)
        print()
        text = format_run_summary(result, "mock")
        text = text.replace(str(Path(tmp).resolve()), "<temp>").replace(
            str(HERE / "workspace"), "examples/agent_demo/workspace"
        )
        print(re.sub(r"\n(Run id|Audit trail).*", "", text))
        print()
        print("Ledger after the run:")
        print(format_ledger(Ledger(memory)))
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
