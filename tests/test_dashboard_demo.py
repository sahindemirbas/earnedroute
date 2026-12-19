"""The dashboard demo script builds a mock database with the interesting cases."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dashboard_demo_script_builds_database(tmp_path):
    env = dict(os.environ)
    for name in list(env):
        if name.endswith("_API_KEY"):
            env.pop(name)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dashboard_demo.py"), "demo"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr
    assert "dashboard --db" in proc.stdout
    dbs = list((tmp_path / "demo").glob("*.db"))
    assert len(dbs) == 1
    con = sqlite3.connect(dbs[0])
    try:
        escalated = con.execute("SELECT COUNT(*) FROM audit_log WHERE event = 'escalated'").fetchone()[0]
        receipts = con.execute("SELECT COUNT(*) FROM check_receipts").fetchone()[0]
        statuses = {row[0] for row in con.execute("SELECT status FROM lessons")}
        modes = {row[0] for row in con.execute("SELECT mode FROM runs")}
    finally:
        con.close()
    assert escalated >= 1
    assert receipts >= 1
    assert statuses, "no lessons"
    assert modes == {"mock"}
