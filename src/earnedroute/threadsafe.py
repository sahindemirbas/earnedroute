"""A sqlite connection that several threads can share.

Parallel subtasks (docs/parallel-and-sandbox.md) write audit, subtask and
ledger rows from worker threads. The connection is opened with
check_same_thread=False and every statement runs under one lock; rows are read
in full while the lock is held, so no thread ever steps a cursor that another
thread is using.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from typing import Any


class LockedResult:
    """The rows and counters of one executed statement, fetched under the lock."""

    def __init__(self, cursor: sqlite3.Cursor) -> None:
        self.description = cursor.description
        self._rows = cursor.fetchall() if cursor.description is not None else []
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid

    def fetchone(self) -> Any:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[Any]:
        rows, self._rows = self._rows, []
        return rows

    def __iter__(self) -> Iterator[Any]:
        return iter(self.fetchall())


class LockedConnection:
    """Wraps sqlite3.Connection: execute, executescript, commit and close run under one lock."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "lock", threading.RLock())

    def execute(self, sql: str, params: Any = ()) -> LockedResult:
        with self.lock:
            return LockedResult(self._conn.execute(sql, params))

    def executemany(self, sql: str, params: Any) -> LockedResult:
        with self.lock:
            return LockedResult(self._conn.executemany(sql, params))

    def executescript(self, script: str) -> LockedResult:
        with self.lock:
            return LockedResult(self._conn.executescript(script))

    def commit(self) -> None:
        with self.lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self.lock:
            self._conn.rollback()

    def close(self) -> None:
        with self.lock:
            self._conn.close()

    def __enter__(self) -> LockedConnection:
        self.lock.acquire()
        self._conn.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        try:
            return self._conn.__exit__(*exc)
        finally:
            self.lock.release()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._conn, name, value)
