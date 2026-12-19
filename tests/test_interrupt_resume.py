"""Resume after a real interruption: the CLI in a subprocess, stopped by SIGINT or SIGKILL mid-subtask."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .conftest import ROOT

# Runs the CLI with a mock provider that logs every prompt and, on the first call for the marked subtask,
# writes a marker file and then blocks until the process is stopped (or, on a worker thread, until the
# test writes a release file after the signal). The moment is set by the marker,
# not by a sleep.
WRAPPER = r"""
import os, sys, threading
from pathlib import Path
from earnedroute.providers import mock

log, marker, hold = Path(os.environ["ER_LOG"]), Path(os.environ["ER_MARKER"]), os.environ.get("ER_HOLD", "")
plain = mock.MockProvider.complete

def complete(self, request):
    text = (request.system or "") + " " + request.prompt + " " + " ".join(m.content for m in request.messages or ())
    with log.open("a") as fh:
        fh.write(request.model + "\t" + " ".join(text.split())[:300] + "\n")
    if hold and hold in text and not marker.exists():
        marker.write_text("reached")
        release = marker.with_name("release")
        for _ in range(3000):  # SIGINT lands here in the main thread; a worker thread waits for the test
            if release.exists():
                break
            threading.Event().wait(0.02)
    return plain(self, request)

mock.MockProvider.complete = complete
from earnedroute.cli import main
sys.exit(main(sys.argv[1:]))
"""

JOB = """name: three-notes
goal: three independent notes
subtasks:
  - id: s0
    task_type: extraction
    prompt: Note number zero.
  - id: s1
    task_type: extraction
    prompt: Note number one.
  - id: s2
    task_type: extraction
    prompt: Note number two.
    depends_on: [s1]
"""


def _env(tmp_path: Path, hold: str) -> dict[str, str]:
    return dict(
        os.environ,
        PYTHONPATH=str(ROOT / "src"),
        ER_LOG=str(tmp_path / "calls.log"),
        ER_MARKER=str(tmp_path / "reached"),
        ER_HOLD=hold,
    )


def _cli(tmp_path: Path, *args: str, hold: str = "") -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", WRAPPER, *args, "--db", "er.db"],
        cwd=tmp_path,
        env=_env(tmp_path, hold),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _calls(tmp_path: Path) -> list[str]:
    path = tmp_path / "calls.log"
    return path.read_text().splitlines() if path.exists() else []


def _stored(tmp_path: Path) -> tuple[str, set[str]]:
    with sqlite3.connect(tmp_path / "er.db") as conn:
        run_id = conn.execute("SELECT run_id FROM runs").fetchone()[0]
        rows = conn.execute("SELECT subtask_id, result_json FROM subtask_state WHERE run_id = ?", (run_id,))
        return run_id, {sid for sid, data in rows if json.loads(data)["status"] == "done"}


NOTES = {"s0": "Note number zero", "s1": "Note number one", "s2": "Note number two"}


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGKILL])
def test_resume_after_interruption_reruns_only_the_interrupted_subtask(tmp_path, sig, workers):
    (tmp_path / "job.yaml").write_text(JOB)
    if workers > 1:
        policy = (ROOT / "config" / "policy.yaml").read_text()
        (tmp_path / "policy.yaml").write_text(policy + f"\nparallel:\n  max_workers: {workers}\n")
    proc = _cli(tmp_path, "run", "job.yaml", "--mock", "--yes", "--json", hold="Note number one")
    deadline = time.monotonic() + 30
    while not (tmp_path / "reached").exists():
        assert proc.poll() is None and time.monotonic() < deadline, proc.communicate()[0]
        time.sleep(0.02)
    proc.send_signal(sig)
    (tmp_path / "release").write_text("go")
    out, _ = proc.communicate(timeout=30)
    if sig == signal.SIGINT:
        assert proc.returncode == 130 and "Traceback" not in out, out
        assert json.loads(out)["stop_reason"] == "interrupted"
    else:
        assert proc.returncode == -signal.SIGKILL
    before = _calls(tmp_path)
    run_id, finished = _stored(tmp_path)
    assert "s1" not in finished and "s2" not in finished
    assert not any(NOTES["s2"] in c for c in before)
    if workers == 1:
        assert finished == {"s0"}

    resumed = _cli(tmp_path, "resume", run_id, "--mock", "--yes")
    text, _ = resumed.communicate(timeout=60)
    assert resumed.returncode == 0, text
    after = _calls(tmp_path)[len(before) :]
    for sid in finished:  # finished before the stop: reloaded, not re-run
        assert not any(NOTES[sid] in c for c in after)
    assert any(NOTES["s1"] in c for c in after)  # interrupted: restarted from its beginning
    assert any(NOTES["s2"] in c for c in after)
    assert "Status: completed" in text and "Resumed: yes" in text
    assert ("did not finish cleanly" in text) == (sig == signal.SIGKILL)
