import re
import subprocess
import sys

from earnedroute.cli import main

from .conftest import GOAL_JOB, MODELS_YAML, POLICY_YAML, ROOT, SAMPLE_JOB

COMMON = ["--models", str(MODELS_YAML), "--policy", str(POLICY_YAML)]


def run_id_from(text):
    return re.search(r"Run id: (\w+)", text).group(1)


def test_cli_mock_run_and_audit(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    code = main(["run", str(SAMPLE_JOB), "--mock", "--yes", "--db", db, *COMMON])
    out = capsys.readouterr().out
    assert code == 0
    assert "Status: completed" in out
    assert "simulated" in out
    for name in ("extract", "analyse", "draft", "publish"):
        assert name in out
    assert "budget left" in out
    run_id = run_id_from(out)

    assert main(["audit", run_id, "--db", db]) == 0
    trail = capsys.readouterr().out
    assert "run_started" in trail and "run_finished" in trail and "review" in trail


def test_cli_no_approve_rejects_publish(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    code = main(["run", str(SAMPLE_JOB), "--mock", "--no-approve", "--db", db, *COMMON])
    out = capsys.readouterr().out
    assert code == 3
    assert re.search(r"publish\s+rejected", out)


def test_cli_models_and_errors(tmp_path, capsys):
    assert main(["models", "--models", str(MODELS_YAML)]) == 0
    out = capsys.readouterr().out
    assert "mock-alpha-small" in out and "price unverified" in out
    assert main(["audit", "missing", "--db", str(tmp_path / "x.db")]) == 2
    assert main(["run", "does-not-exist.yaml", "--mock", *COMMON]) == 2


def test_console_entry_point_end_to_end(tmp_path):
    db = str(tmp_path / "e2e.db")
    proc = subprocess.run(
        [sys.executable, "-m", "earnedroute", "run", "examples/sample_job.yaml", "--mock", "--yes",
         "--db", db],
        cwd=ROOT, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Status: completed" in proc.stdout


def test_cli_goal_only_job_uses_model_planner(tmp_path, capsys):
    code = main(["run", str(GOAL_JOB), "--mock", "--yes", "--db", str(tmp_path / "g.db"), *COMMON])
    out = capsys.readouterr().out
    assert code == 0
    assert "Plan: proposed by mock-beta-large (done), 3 subtasks" in out
    for name in ("gather", "analyse", "write"):
        assert name in out
