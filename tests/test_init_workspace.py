"""`earnedroute init` scaffolds a small workspace job whose printed mock command runs."""

from __future__ import annotations

import shlex

from earnedroute.cli import main


def test_init_scaffolds_workspace_job_and_printed_command_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(name, raising=False)
    assert main(["init", "--dir", "proj"]) == 0
    out = capsys.readouterr().out
    project = tmp_path / "proj"
    for name in ("workspace_job.yaml", "workspace/menu/prices.py", "workspace/tests/test_prices.py"):
        assert (project / name).is_file(), name
    assert "earnedroute-runs/" in (project / ".gitignore").read_text(encoding="utf-8")

    line = next(ln for ln in out.splitlines() if ln.startswith("Workspace job"))
    command = line.split(": ", 1)[1]
    assert command.startswith("cd proj && earnedroute run workspace_job.yaml --mock")
    cd_part, run_part = command.split(" && ")
    monkeypatch.chdir(tmp_path / shlex.split(cd_part)[1])
    argv = shlex.split(run_part)[1:] + ["--db", str(tmp_path / "r.db")]
    assert main(argv) == 0
    run_out = capsys.readouterr().out
    assert "Status: completed" in run_out
    assert "agent mode" in run_out
    # The run works on a copy; the scaffolded bug is still in the original folder.
    assert "unit_price + quantity" in (project / "workspace" / "menu" / "prices.py").read_text(encoding="utf-8")
    assert (project / "earnedroute-runs").is_dir()
