"""Build a mock run database that shows the dashboard's interesting cases.

    python scripts/dashboard_demo.py demo-folder

Everything runs on the deterministic mock provider: no API keys, no network.
The model turns are scripted; the file edits and the check commands are real
and run on a copy of a tiny workspace inside the folder. The database holds:

- a workspace job whose first route makes a wrong fix, is rejected by the
  reviewer twice and is escalated to the stronger route, with a high risk
  level that raises the review depth, and check receipts
- a planned job that runs in parallel, with a plan verification verdict
- a few small jobs that add ledger evidence over several runs
- a few proxy requests made through `earnedroute serve` in mock mode
- one pending and one approved lesson

The script prints the command that opens the dashboard on the database.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from earnedroute.approval import Policy, approve_all  # noqa: E402
from earnedroute.lessons import APPROVED, LessonStore  # noqa: E402
from earnedroute.memory import Memory  # noqa: E402
from earnedroute.orchestrator import Orchestrator  # noqa: E402
from earnedroute.planner import Job, Subtask  # noqa: E402
from earnedroute.providers.mock import MockProvider, MockScenario, final_turn, tool_turn, verdict_turn  # noqa: E402
from earnedroute.proxy import Proxy, ServeConfig, make_server  # noqa: E402
from earnedroute.roster import load_roster  # noqa: E402

DB_NAME = "dashboard-demo.db"
CALC = "def add(a, b):\n    return a - b\n"
CHECK = "import sys\nfrom calc import add\nsys.exit(0 if add(2, 3) == 5 else 1)\n"
RUN_CHECK = ("run_command", {"command": "python3 check.py"})
WRONG_FIX = ("replace_in_file", {"path": "calc.py", "old_text": "return a - b", "new_text": "return b - a"})
WRONG_AGAIN = ("replace_in_file", {"path": "calc.py", "old_text": "return b - a", "new_text": "return a * b"})
STRONG_FIX = ("write_file", {"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"})
REVIEW = (tool_turn(("read_file", {"path": "calc.py"})), tool_turn(RUN_CHECK), verdict_turn())

POLICY = {
    "actions": {"generate": "auto", "tool": "auto", "summarise": "auto"},
    "routing": {"learned": True, "min_samples": 2, "min_success_bound": 0.1},
    "roles": {"plan_verifier": "mock-large-b"},
    "plan_verifier": {"enabled": True, "on_revise": "proceed"},
    "risk": {
        "default": "low",
        "high_paths": ["*calc*"],
        "review": {"low": "review", "medium": "review", "high": "thorough"},
    },
    "parallel": {"max_workers": 2},
    "lessons": {"enabled": True, "extract": "rule", "max_inject": 2},
    "commands": {"allow": ["python3"], "sandbox": "off"},
}


def scenarios() -> dict[str, MockScenario]:
    return {
        "mock-small-a": MockScenario(
            agent_script=(tool_turn(WRONG_FIX), final_turn("Swapped the operands. Done.")),
            revision_script=(tool_turn(WRONG_AGAIN), final_turn("Now multiplies. Fixed.")),
        ),
        "mock-large-a": MockScenario(
            agent_script=(
                tool_turn(STRONG_FIX),
                tool_turn(RUN_CHECK),
                final_turn("add() now returns the sum; check.py exits 0."),
            )
        ),
        "mock-small-b": MockScenario(review_script=REVIEW),
        "mock-large-b": MockScenario(
            review_script=REVIEW, plan_verdicts=("REVISE: say which dates count as deadlines",)
        ),
    }


def orchestrator(roster, memory: Memory, folder: Path, provider: MockProvider | None = None) -> Orchestrator:
    return Orchestrator(
        roster,
        {"mock": provider or MockProvider(scenarios())},
        memory=memory,
        policy=Policy.from_dict(POLICY),
        approval=approve_all,
        sleep=lambda s: None,
        runs_dir=folder / "runs",
    )


def proxy_requests(roster, db: Path, n: int = 3) -> None:
    proxy = Proxy(
        roster,
        {"mock": MockProvider()},
        policy=Policy.from_dict(POLICY),
        config=ServeConfig(),
        db_path=db,
        budget_usd=0.5,
        mode="mock",
        sleep=lambda s: None,
        env={},
        run_id="serve-demo",
    )
    httpd = make_server(proxy, "127.0.0.1", 0, quiet=True)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        port = httpd.server_address[1]
        asks = [
            "Classify this ticket: the invoice total is wrong.",
            "Extract the due date from: pay by 3 May.",
            "Draft a two-line reply to a late delivery complaint.",
        ]
        for text in asks[:n]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            body = json.dumps({"model": "earnedroute/auto", "messages": [{"role": "user", "content": text}]})
            conn.request("POST", "/v1/chat/completions", body=body, headers={"content-type": "application/json"})
            conn.getresponse().read()
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        proxy.finish()


def build(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    db = folder / DB_NAME
    if db.exists():
        raise SystemExit(f"error: {db} exists; pick an empty folder")
    workspace = folder / "demo-workspace"
    workspace.mkdir(exist_ok=True)
    (workspace / "calc.py").write_text(CALC)
    (workspace / "check.py").write_text(CHECK)
    roster = load_roster(ROOT / "config" / "roster.yaml")
    with Memory(db) as memory:
        for i, task in enumerate(("Extract the invoice numbers.", "Classify the three tickets by urgency.")):
            job = Job(
                name="warm-up",
                goal="",
                subtasks=(Subtask(f"s{i}", task, "extraction" if i == 0 else "classification", max_tokens=200),),
            )
            orchestrator(roster, memory, folder).run(job, run_id=f"warmup-{i + 1}")
        orchestrator(roster, memory, folder).run(
            Job(
                name="deadlines-note",
                goal="Extract the dates from the contract, then draft a short note about the deadlines.",
            ),
            run_id="plan-parallel",
        )
        job = Job(
            name="fix-calc",
            goal="Make add() in calc.py return the sum.",
            subtasks=(
                Subtask(
                    "fix_add",
                    "Make add() in calc.py return the sum so that python3 check.py exits 0.",
                    "coding",
                    route="mock-small-a",
                    done_criteria=("`python3 check.py` exits 0",),
                ),
            ),
        )
        orchestrator(roster, memory, folder).run(job, workspace=workspace, run_id="fix-calc")
        store = LessonStore.for_memory(memory)
        if not store.entries(APPROVED):
            lid, _ = store.add_candidate(
                "coding", "Run the check command before reporting a fix as done.", source="review"
            )
            store.set_status(lid, APPROVED)
        store.add_candidate("extraction", "Quote the source line for each date you extract.", source="review")
    proxy_requests(roster, db)
    return db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folder", help="folder for the database and the workspace copy (created if missing)")
    args = parser.parse_args(argv)
    # The check commands run with this Python's environment.
    os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
    db = build(Path(args.folder))
    print(f"Mock demo database written to {db} (simulated model calls, no network).")
    print("Open it with:")
    print(f"  earnedroute dashboard --db {db}")
    print("  then http://127.0.0.1:8788/dashboard#run=fix-calc")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
