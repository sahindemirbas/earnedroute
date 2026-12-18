import json
import subprocess
import sys

from earnedroute.cli import main
from earnedroute.ledger import BAD, Ledger
from earnedroute.memory import Memory

from .conftest import GOAL_JOB, LIVE_ROSTER_YAML, ROOT, ROSTER_YAML, SAMPLE_JOB


def test_cli_mock_run_and_audit(tmp_path, capsys):
    db = str(tmp_path / "a.db")
    assert main(["run", str(SAMPLE_JOB), "--mock", "--yes", "--db", db, "--run-id", "r1"]) == 0
    out = capsys.readouterr().out
    assert "completed" in out and "mock" in out
    assert main(["audit", "r1", "--db", db]) == 0
    assert "assigned" in capsys.readouterr().out


def test_cli_no_approve_rejects_publish(tmp_path, capsys):
    code = main(["run", str(SAMPLE_JOB), "--mock", "--no-approve", "--db", str(tmp_path / "a.db")])
    assert code != 0 or "rejected" in capsys.readouterr().out


def test_cli_goal_only_job_uses_orchestrator(tmp_path, capsys):
    assert main(["run", str(GOAL_JOB), "--mock", "--yes", "--db", str(tmp_path / "a.db"), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["plan_source"] == "orchestrator"


def test_cli_live_without_keys_is_a_usage_error(tmp_path, capsys, monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST"):
        monkeypatch.delenv(var, raising=False)
    assert main(["run", str(SAMPLE_JOB), "--roster", str(LIVE_ROSTER_YAML), "--db", str(tmp_path / "a.db")]) == 2
    assert "missing key: set ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_cli_roster_marks_demotions_and_ledger_reset(tmp_path, capsys):
    db = str(tmp_path / "a.db")
    with Memory(db) as memory:
        for _ in range(3):
            Ledger(memory).record("mock-small-a", "coding", BAD)
    assert main(["roster", "--roster", str(ROSTER_YAML), "--db", db]) == 0
    assert "DEMOTED for coding" in capsys.readouterr().out
    assert main(["ledger", "--db", db]) == 0
    assert "mock-small-a" in capsys.readouterr().out
    assert main(["ledger", "--db", db, "--reset"]) == 0
    capsys.readouterr()
    assert main(["roster", "--roster", str(ROSTER_YAML), "--db", db]) == 0
    assert "DEMOTED" not in capsys.readouterr().out


def test_cli_roster_check_reports_errors_and_warnings(tmp_path, capsys):
    assert main(["roster", "--check", "--roster", str(ROSTER_YAML)]) == 0
    assert "0 warning(s)" in capsys.readouterr().out
    bad = tmp_path / "roster.yaml"
    bad.write_text("routes:\n  - name: x\n    provider: mock\n    family: a\n    tier: 1\n"
                   "    default_for: [poetry]\n    use_for: u\n    avoid: a\n")
    assert main(["roster", "--check", "--roster", str(bad)]) == 4
    out = capsys.readouterr().out
    assert "unknown task type 'poetry'" in out and "missing 'pricing'" in out
    lonely = tmp_path / "lonely.yaml"
    lonely.write_text("routes:\n  - name: x\n    provider: openai\n    model_id: m\n    family: a\n    tier: 1\n"
                      "    default_for: [coding]\n    use_for: u\n    avoid: a\n"
                      "    pricing: {input_per_mtok: 0, output_per_mtok: 0, verified: false}\n"
                      "  - name: y\n    provider: openai\n    model_id: n\n    family: a\n    tier: 2\n"
                      "    default_for: [review]\n    use_for: u\n    avoid: a\n"
                      "    pricing: {input_per_mtok: 1, output_per_mtok: 2}\n")
    assert main(["roster", "--check", "--roster", str(lonely)]) == 0
    out = capsys.readouterr().out
    assert "no enabled reviewer from a different family" in out
    assert "no escalation target" in out and "price missing or unverified" in out


def test_cli_smoke_mock_reports_each_route(capsys):
    assert main(["smoke", "--mock", "--roster", str(ROSTER_YAML)]) == 0
    out = capsys.readouterr().out
    assert "mock-small-a" in out and " ok " in out and "0 failed" in out


def test_console_entry_point_end_to_end(tmp_path):
    exe = ROOT / ".venv" / "bin" / "earnedroute"
    cmd = [str(exe)] if exe.exists() else [sys.executable, "-m", "earnedroute.cli"]
    proc = subprocess.run([*cmd, "run", str(SAMPLE_JOB), "--mock", "--yes", "--db", str(tmp_path / "e.db")],
                          capture_output=True, text=True, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr


def test_roster_check_explains_the_default_rule_and_warns_on_name_order_ties(tmp_path, capsys):
    import yaml

    data = yaml.safe_load(ROSTER_YAML.read_text())
    assert main(["roster", "--check", "--roster", str(ROSTER_YAML)]) == 0
    out = capsys.readouterr().out
    assert "lowest tier, then lowest price, then name" in out
    assert "by name order" not in out
    small = [r for r in data["routes"] if r["tier"] == 1 and "extraction" in r.get("default_for", [])]
    assert len(small) >= 2
    for r in small:
        r["pricing"] = dict(small[0]["pricing"])
    tied = tmp_path / "roster.yaml"
    tied.write_text(yaml.safe_dump(data))
    assert main(["roster", "--check", "--roster", str(tied)]) == 0
    out = capsys.readouterr().out
    assert "task type 'extraction': routes with the same tier and price" in out


def test_live_roster_has_one_default_per_task_type():
    from earnedroute.roster import load_roster

    roster = load_roster(ROOT / "evals" / "roster_live.yaml")
    defaults = {t: [r.name for r in roster.defaults_for(t)] for t in roster.task_types}
    assert all(len(names) == 1 for names in defaults.values()), defaults
    assert defaults["coding"] == ["claude-opus-5-5"] and defaults["review"] == ["gemini-3.5-flash-lite"]
    assert defaults["reasoning"] == ["claude-sonnet-5-5"]
    assert defaults["extraction"] == defaults["drafting"] == ["claude-haiku-5-5"]
