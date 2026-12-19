"""Regenerate the command output blocks in README.md and docs/ from real runs.

    python scripts/update_readme.py           # rewrite the blocks in place
    python scripts/update_readme.py --check   # exit 1 if README.md is out of date

Each block sits between `<!-- output:NAME:start -->` and `<!-- output:NAME:end -->`
markers. The runs use the mock provider and a fixed run id, so the output is
deterministic. tests/test_readme.py runs the same check.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import os
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
RUN_ID = "a1b2c3d4e5f6"


def _capture(fn: Callable[[], object]) -> str:
    buffer = io.StringIO()
    old = os.getcwd()
    os.chdir(ROOT)
    try:
        with contextlib.redirect_stdout(buffer):
            fn()
    finally:
        os.chdir(old)
    return buffer.getvalue().rstrip("\n")


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def goal_run() -> str:
    from earnedroute.cli import main

    with tempfile.TemporaryDirectory() as tmp:
        return _capture(
            lambda: main(
                [
                    "run",
                    "examples/goal_only_job.yaml",
                    "--mock",
                    "--yes",
                    "--run-id",
                    RUN_ID,
                    "--db",
                    f"{tmp}/r.db",
                ]
            )
        )


def demo_run() -> str:
    demo = _load_script(ROOT / "examples" / "supplier_review" / "run_demo.py", "readme_demo")
    with tempfile.TemporaryDirectory() as tmp:
        out = _capture(lambda: demo.main(["--mock", "--yes", "--run-id", RUN_ID, "--out", tmp]))
        out = out.replace(os.path.relpath(Path(tmp) / "demo.db", ROOT), "examples/supplier_review/output/demo.db")
    return out


def eval_table() -> str:
    from earnedroute.evaluation import load_tasks, mock_providers, run_evaluation, summary_table
    from earnedroute.roster import load_roster

    tasks = load_tasks(ROOT / "evals" / "tasks")
    roster = load_roster(ROOT / "config" / "roster.yaml")
    return summary_table(run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True))


def ledger_demo() -> str:
    demo = _load_script(ROOT / "examples" / "ledger_demo" / "run_demo.py", "readme_ledger_demo")
    return _capture(lambda: demo.main([]))


def agent_demo() -> str:
    """The keyless agent demo, trimmed: plan, first rejection, escalation, pass, summary row, ledger."""
    demo = _load_script(ROOT / "examples" / "agent_demo" / "run_demo.py", "readme_agent_demo")
    old_path = os.environ.get("PATH", "")
    try:
        lines = _capture(lambda: demo.main([])).splitlines()
    finally:
        os.environ["PATH"] = old_path

    def index(prefix: str, start: int = 0) -> int:
        return next(i for i in range(start, len(lines)) if lines[i].strip().startswith(prefix))

    plan = index("plan ")
    first_finding = index("finding:")
    escalated = index("escalated from")
    passed = index("verdict from", escalated)
    end_pass = passed + 1
    while end_pass < len(lines) and lines[end_pass].startswith("    "):
        end_pass += 1
    header = index("Subtask ")
    ledger = index("Ledger after the run:")
    row = re.sub(r"\d+\.\d{6}$", "(simulated)", lines[header + 2])
    out = (
        lines[plan : first_finding + 1]
        + ["  ... revision 1 on mock-small-a, rejected again with the same evidence ..."]
        + lines[escalated : escalated + 1]
        + ["  ... mock-large-a fixes the bug and runs the tests ..."]
        + lines[passed - 1 : end_pass]
        + [""]
        + [lines[header].replace("Cost USD", "Cost").rstrip(), lines[header + 1], row]
        + [""]
        + lines[ledger : ledger + 5]
    )
    return "\n".join(line.rstrip() for line in out)


BLOCKS: dict[str, Callable[[], str]] = {
    "agent-demo": agent_demo,
    "goal-run": goal_run,
    "ledger-demo": ledger_demo,
    "demo-run": demo_run,
    "eval-table": eval_table,
}


# Which file holds which block. Every block must appear exactly where it is listed.
FILES: dict[str, tuple[str, ...]] = {
    "README.md": ("agent-demo",),
    "docs/how-it-works.md": ("goal-run", "ledger-demo", "demo-run"),
    "docs/evaluation.md": ("eval-table",),
}


def render(text: str, names: tuple[str, ...] = FILES["README.md"], label: str = "README.md") -> str:
    for name in names:
        producer = BLOCKS[name]
        pattern = re.compile(
            rf"(<!-- output:{name}:start -->\n```(?:text)?\n)(.*?)(```\n<!-- output:{name}:end -->)", re.DOTALL
        )
        if not pattern.search(text):
            raise SystemExit(f"{label} has no block named {name}")
        body = producer()
        text = pattern.sub(lambda m, body=body: m.group(1) + body + "\n" + m.group(3), text)
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    stale = []
    for rel, names in FILES.items():
        path = README.parent / rel
        current = path.read_text(encoding="utf-8")
        fresh = render(current, names, rel)
        if fresh != current:
            stale.append(rel)
            if not args.check:
                path.write_text(fresh, encoding="utf-8")
    if args.check and stale:
        print(f"output blocks are out of date in {', '.join(stale)}; run python scripts/update_readme.py")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
