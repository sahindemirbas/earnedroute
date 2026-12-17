"""SQLite memory: run records, per-subtask results, an append-only audit log and route outcomes."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    job_name TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    stop_reason TEXT,
    budget_usd REAL NOT NULL,
    spent_usd REAL NOT NULL DEFAULT 0,
    iterations INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    finished_at REAL
);
CREATE TABLE IF NOT EXISTS subtask_results (
    run_id TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    task_type TEXT,
    status TEXT NOT NULL,
    route TEXT,
    reviewer TEXT,
    review_status TEXT,
    approval_status TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0,
    output TEXT,
    error TEXT,
    PRIMARY KEY (run_id, subtask_id)
);
CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts REAL NOT NULL,
    event TEXT NOT NULL,
    subtask_id TEXT,
    data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_run ON audit_log (run_id, seq);
CREATE TABLE IF NOT EXISTS route_outcomes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    route TEXT NOT NULL,
    task_type TEXT NOT NULL,
    grade TEXT NOT NULL,
    run_id TEXT,
    subtask_id TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outcomes ON route_outcomes (route, task_type, seq);
"""

SUBTASK_FIELDS = (
    "subtask_id",
    "task_type",
    "status",
    "route",
    "reviewer",
    "review_status",
    "approval_status",
    "cost_usd",
    "calls",
    "output",
    "error",
)


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    run_id: str
    ts: float
    event: str
    subtask_id: str | None
    data: dict[str, Any]


class Memory:
    def __init__(self, path: str | Path = ":memory:", *, clock: Callable[[], float] = time.time):
        self.path = str(path)
        self._clock = clock
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Rename columns of databases written by version 0.1 (capability and model)."""
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(subtask_results)")}
        for old, new in (("capability", "task_type"), ("model", "route")):
            if old in columns and new not in columns:
                self.conn.execute(f"ALTER TABLE subtask_results RENAME COLUMN {old} TO {new}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Memory:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def start_run(self, run_id: str, job_name: str, budget_usd: float, mode: str) -> None:
        self.conn.execute(
            "INSERT INTO runs (run_id, job_name, mode, status, budget_usd, started_at) "
            "VALUES (?, ?, ?, 'running', ?, ?)",
            (run_id, job_name, mode, budget_usd, self._clock()),
        )
        self.conn.commit()

    def finish_run(
        self, run_id: str, status: str, spent_usd: float, iterations: int, stop_reason: str | None
    ) -> None:
        self.conn.execute(
            "UPDATE runs SET status = ?, spent_usd = ?, iterations = ?, stop_reason = ?, "
            "finished_at = ? WHERE run_id = ?",
            (status, spent_usd, iterations, stop_reason, self._clock(), run_id),
        )
        self.conn.commit()

    def record_subtask(self, run_id: str, result: dict[str, Any]) -> None:
        values = [result.get(name) for name in SUBTASK_FIELDS]
        self.conn.execute(
            f"INSERT OR REPLACE INTO subtask_results (run_id, {', '.join(SUBTASK_FIELDS)}) "
            f"VALUES (?, {', '.join('?' for _ in SUBTASK_FIELDS)})",
            [run_id, *values],
        )
        self.conn.commit()

    def audit(self, run_id: str, event: str, subtask_id: str | None = None, **data: Any) -> None:
        self.conn.execute(
            "INSERT INTO audit_log (run_id, ts, event, subtask_id, data_json) VALUES (?, ?, ?, ?, ?)",
            (run_id, self._clock(), event, subtask_id, json.dumps(data, sort_keys=True, default=str)),
        )
        self.conn.commit()

    def get_audit(self, run_id: str) -> list[AuditEntry]:
        rows = self.conn.execute(
            "SELECT seq, run_id, ts, event, subtask_id, data_json FROM audit_log "
            "WHERE run_id = ? ORDER BY seq",
            (run_id,),
        ).fetchall()
        return [
            AuditEntry(r["seq"], r["run_id"], r["ts"], r["event"], r["subtask_id"], json.loads(r["data_json"]))
            for r in rows
        ]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_subtasks(self, run_id: str) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM subtask_results WHERE run_id = ? ORDER BY rowid", (run_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    # route outcomes (used by ledger.Ledger)

    def add_outcome(self, route: str, task_type: str, grade: str, run_id: str = "", subtask_id: str = "") -> None:
        self.conn.execute(
            "INSERT INTO route_outcomes (route, task_type, grade, run_id, subtask_id, ts) VALUES (?, ?, ?, ?, ?, ?)",
            (route, task_type, grade, run_id, subtask_id, self._clock()),
        )
        self.conn.commit()

    def recent_outcomes(self, route: str, task_type: str, limit: int) -> list[str]:
        """Most recent grades for a route and task type, oldest first."""
        rows = self.conn.execute(
            "SELECT grade FROM route_outcomes WHERE route = ? AND task_type = ? ORDER BY seq DESC LIMIT ?",
            (route, task_type, limit),
        ).fetchall()
        return [r["grade"] for r in reversed(rows)]

    def outcome_counts(self) -> list[tuple[str, str, dict[str, int]]]:
        rows = self.conn.execute(
            "SELECT route, task_type, grade, COUNT(*) AS n FROM route_outcomes "
            "GROUP BY route, task_type, grade ORDER BY route, task_type"
        ).fetchall()
        out: dict[tuple[str, str], dict[str, int]] = {}
        for row in rows:
            out.setdefault((row["route"], row["task_type"]), {})[row["grade"]] = row["n"]
        return [(route, task_type, counts) for (route, task_type), counts in out.items()]

    def delete_outcomes(self, route: str | None = None, task_type: str | None = None) -> int:
        clauses, params = [], []
        if route is not None:
            clauses.append("route = ?")
            params.append(route)
        if task_type is not None:
            clauses.append("task_type = ?")
            params.append(task_type)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self.conn.execute(f"DELETE FROM route_outcomes{where}", params)
        self.conn.commit()
        return cursor.rowcount
