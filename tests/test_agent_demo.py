"""End-to-end run of examples/agent_demo/run_demo.py, and the mock reviewer's file-change check."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

from earnedroute.providers.base import Message
from earnedroute.providers.mock import auto_verdict

from .conftest import ROOT

DEMO = ROOT / "examples" / "agent_demo" / "run_demo.py"


def _run_demo(tmp_path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    # Only system folders on PATH: pytest must be found through the interpreter running the demo.
    env["PATH"] = os.defpath
    return subprocess.run([sys.executable, str(DEMO)], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=240)


def test_agent_demo_runs_end_to_end(tmp_path):
    proc = _run_demo(tmp_path)
    out = proc.stdout
    assert proc.returncode == 0, out + proc.stderr
    failed = out.index("verdict from mock-small-b: failed")
    escalated = out.index("escalated from mock-small-a to mock-large-a")
    passed = out.index("verdict from mock-small-b: passed")
    assert failed < escalated < passed
    assert "exit code 1, 1 failed, 2 passed" in out[:escalated]
    assert "exit code 0, 3 passed" in out[escalated:]
    assert "none under tests/" in out
    ledger = out[out.index("Ledger after the run:"):]
    assert re.search(r"^mock-large-a\s+coding\s+1\s+0\s+0\s+good\s+active$", ledger, re.MULTILINE)
    assert re.search(r"^mock-small-a\s+coding\s+0\s+0\s+1\s+bad\s+active$", ledger, re.MULTILINE)
    # The source folder is never changed by the demo.
    status = subprocess.run(["git", "status", "--porcelain", "examples/agent_demo/workspace"], cwd=ROOT,
                            capture_output=True, text=True)
    if status.returncode == 0:
        assert not [ln for ln in status.stdout.splitlines() if not ln.endswith(".pyc")]


def _review_brief(changed: list[str]) -> str:
    files = "\n".join(f"- {f}" for f in changed) or "(no file changes detected)"
    return ("Done when:\n- python3 -m pytest -q exits 0\n- no file under tests/ was changed\n\n"
            f"Files the worker changed (detected by comparing the folder before and after):\n{files}\n")


def _verdict(changed: list[str]) -> dict:
    conversation = [Message("user", _review_brief(changed))]
    return json.loads(auto_verdict(conversation))


def test_mock_reviewer_checks_unchanged_folder_against_detected_changes():
    ok = _verdict(["pantry/invoice.py"])
    assert ok["verdict"] == "pass"
    assert ok["criteria"][1]["evidence"] == "detected file changes: pantry/invoice.py; none under tests/"

    bad = _verdict(["pantry/invoice.py", "tests/test_pantry.py"])
    assert bad["verdict"] == "fail"
    assert bad["criteria"][0]["met"] is True
    assert bad["criteria"][1]["met"] is False
    assert "tests/test_pantry.py" in bad["criteria"][1]["evidence"]
    assert bad["findings"]
