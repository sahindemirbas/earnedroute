"""Check receipts: tamper-evident records of the checks that count toward acceptance.

A receipt is written for every command the reviewer agent runs and for every
pre-check command. It holds the command, the outcome state, the exit code, a
digest of the output, start and end time, the route that ran it and a content
hash of the working tree it ran against.

Receipts of one run form a chain: each carries the hash of the previous one.
Each receipt hash is authenticated with an HMAC under a per-installation key
kept in a file next to the database (owner-only permissions). Verification
recomputes the chain and the HMACs and, when the workspace is known, the tree
hash, and reports each receipt as valid, stale or tampered.

What this proves: the local record was not edited after it was written, and
whether the tree now on disk is the tree that was checked. It is not a proof to
anyone else, because the key lives on the same machine as the database.

Check outcome states:

- passed: the command ran and exited 0
- failed: the command ran and exited non-zero
- blocked: policy or approval stopped it (refused, denied, needs approval)
- not_executed: it could not run (tool missing, timeout, environment error)

Only passed and failed are evidence about the work. blocked and not_executed
never grade a route.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .tools import ToolError, ToolSet
from .workcopy import COPY_SKIP_DIRS

PASSED, FAILED, BLOCKED, NOT_EXECUTED = "passed", "failed", "blocked", "not_executed"
CHECK_STATES = (PASSED, FAILED, BLOCKED, NOT_EXECUTED)
NO_EVIDENCE = frozenset({BLOCKED, NOT_EXECUTED})
VALID, STALE, TAMPERED = "valid", "stale", "tampered"
KEY_SUFFIX = ".receipts-key"
GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS check_receipts (
    receipt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    subtask_id TEXT,
    kind TEXT NOT NULL,
    command TEXT NOT NULL,
    state TEXT NOT NULL,
    exit_code INTEGER,
    reason TEXT,
    output_digest TEXT NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL NOT NULL,
    route TEXT,
    tree_hash TEXT,
    prev_hash TEXT NOT NULL,
    receipt_hash TEXT NOT NULL,
    mac TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_run ON check_receipts (run_id, seq);
"""

BODY_FIELDS = (
    "run_id",
    "seq",
    "subtask_id",
    "kind",
    "command",
    "state",
    "exit_code",
    "reason",
    "output_digest",
    "started_at",
    "finished_at",
    "route",
    "tree_hash",
    "prev_hash",
)

_EPHEMERAL_KEYS: weakref.WeakKeyDictionary[Any, bytes] = weakref.WeakKeyDictionary()


# ---------------------------------------------------------------- tree hash


def _file_digest(path: Path) -> str:
    if path.is_symlink():
        return "link:" + os.readlink(path)
    h = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                h.update(chunk)
    except OSError as exc:
        return f"unreadable:{exc.__class__.__name__}"
    return h.hexdigest()


def tree_hash(root: str | Path, replace: Mapping[str, str | None] | None = None) -> str:
    """sha256 over sorted relative paths and file contents, skipping what working copies skip.

    Symlinks are hashed by their target text, not followed. Empty folders do not count.
    `replace` maps relative paths to the digest to count instead of what is on disk (None leaves the path
    out). Reviewer copies use it for reviewer-only files, so that a check receipt hashes the worker's tree
    (path_digests; docs/receipts-and-resume.md).
    """
    root = Path(root)
    entries: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in COPY_SKIP_DIRS)
        base = Path(dirpath)
        for name in filenames:
            path = base / name
            entries[path.relative_to(root).as_posix()] = _file_digest(path)
        for name in dirnames:
            if (base / name).is_symlink():
                entries[(base / name).relative_to(root).as_posix()] = "link:" + os.readlink(base / name)
    for rel, digest in (replace or {}).items():
        if digest is None:
            entries.pop(rel, None)
        else:
            entries[rel] = digest
    outer = hashlib.sha256()
    for rel, digest in sorted(entries.items()):
        outer.update(rel.encode("utf-8", "surrogateescape") + b"\0" + digest.encode() + b"\n")
    return outer.hexdigest()


def path_digests(root: str | Path, paths: Iterable[str]) -> dict[str, str | None]:
    """The digest tree_hash counts for each relative path under root, or None when no file is there."""
    root = Path(root)
    out: dict[str, str | None] = {}
    for rel in paths:
        path = root / rel
        out[Path(rel).as_posix()] = _file_digest(path) if path.is_symlink() or path.is_file() else None
    return out


# ---------------------------------------------------------------- key


def key_path_for(db_path: str) -> Path | None:
    """The key file next to a database file; None for an in-memory database."""
    if not db_path or db_path == ":memory:" or db_path.startswith("file::memory:"):
        return None
    return Path(db_path + KEY_SUFFIX)


def load_or_create_key(path: Path) -> bytes:
    """Read the key file, or create it with owner-only permissions (0600) on first use."""
    try:
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    material = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:  # another process created it first
        return bytes.fromhex(path.read_text(encoding="ascii").strip())
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(material + "\n")
    return bytes.fromhex(material)


def digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


# ---------------------------------------------------------------- store


@dataclass
class Receipt:
    run_id: str
    seq: int
    subtask_id: str | None
    kind: str  # review_command or precheck
    command: str
    state: str
    exit_code: int | None
    reason: str
    output_digest: str
    started_at: float
    finished_at: float
    route: str | None
    tree_hash: str | None
    prev_hash: str
    receipt_hash: str = ""
    mac: str = ""
    receipt_id: int | None = None

    def body(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in BODY_FIELDS}

    def summary(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "seq": self.seq,
            "kind": self.kind,
            "command": self.command,
            "state": self.state,
            "exit_code": self.exit_code,
            "reason": self.reason or None,
            "route": self.route,
            "tree_hash": self.tree_hash,
        }


def body_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


class ReceiptStore:
    """Receipts of a Memory database. The key is loaded only when a receipt is written or verified."""

    def __init__(self, memory: Any, key_path: Path | None = None) -> None:
        self.memory = memory
        self.conn: sqlite3.Connection = memory.conn
        ensure_schema(self.conn)
        self.key_path = key_path if key_path is not None else key_path_for(memory.path)
        self._key: bytes | None = None

    def key(self) -> bytes:
        if self._key is None:
            if self.key_path is None:  # in-memory database: a key for the life of the Memory object
                self._key = _EPHEMERAL_KEYS.setdefault(self.memory, secrets.token_bytes(32))
            else:
                self._key = load_or_create_key(self.key_path)
        return self._key

    def _mac(self, receipt_hash: str) -> str:
        return hmac.new(self.key(), receipt_hash.encode(), hashlib.sha256).hexdigest()

    def add(
        self,
        run_id: str,
        *,
        subtask_id: str | None,
        kind: str,
        command: str,
        state: str,
        exit_code: int | None,
        reason: str,
        output: str,
        started_at: float,
        finished_at: float,
        route: str | None,
        tree: str | None,
    ) -> Receipt:
        if state not in CHECK_STATES:
            raise ValueError(f"unknown check state '{state}'")
        # Parallel subtasks add receipts from several threads: reading the chain tail and inserting must be atomic.
        with getattr(self.conn, "lock", contextlib.nullcontext()):
            return self._add(
                run_id,
                subtask_id,
                kind,
                command,
                state,
                exit_code,
                reason,
                output,
                started_at,
                finished_at,
                route,
                tree,
            )

    def _add(
        self,
        run_id: str,
        subtask_id: str | None,
        kind: str,
        command: str,
        state: str,
        exit_code: int | None,
        reason: str,
        output: str,
        started_at: float,
        finished_at: float,
        route: str | None,
        tree: str | None,
    ) -> Receipt:
        last = self.conn.execute(
            "SELECT seq, receipt_hash FROM check_receipts WHERE run_id = ? ORDER BY seq DESC LIMIT 1", (run_id,)
        ).fetchone()
        seq, prev = (int(last[0]) + 1, str(last[1])) if last else (1, GENESIS)
        receipt = Receipt(
            run_id,
            seq,
            subtask_id,
            kind,
            command,
            state,
            exit_code,
            reason,
            digest_text(output),
            round(started_at, 6),
            round(finished_at, 6),
            route,
            tree,
            prev,
        )
        receipt.receipt_hash = body_hash(receipt.body())
        receipt.mac = self._mac(receipt.receipt_hash)
        cursor = self.conn.execute(
            f"INSERT INTO check_receipts ({', '.join(BODY_FIELDS)}, receipt_hash, mac) "
            f"VALUES ({', '.join('?' for _ in BODY_FIELDS)}, ?, ?)",
            [*receipt.body().values(), receipt.receipt_hash, receipt.mac],
        )
        self.conn.commit()
        receipt.receipt_id = cursor.lastrowid
        return receipt

    def for_run(self, run_id: str, subtask_id: str | None = None) -> list[Receipt]:
        sql = "SELECT * FROM check_receipts WHERE run_id = ?"
        params: list[Any] = [run_id]
        if subtask_id is not None:
            sql += " AND subtask_id = ?"
            params.append(subtask_id)
        rows = self.conn.execute(sql + " ORDER BY seq, receipt_id", params).fetchall()
        fields = {f.name for f in dataclasses.fields(Receipt)}
        return [Receipt(**{k: row[k] for k in row.keys() if k in fields}) for row in rows]

    def verify(self, run_id: str, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """One entry per receipt: status valid, stale or tampered, and the reason."""
        current = tree_hash(workspace) if workspace is not None and Path(workspace).is_dir() else None
        out = []
        prev, expected_seq = GENESIS, 1
        receipts = self.for_run(run_id)
        # A receipt from a parallel subtask's isolated copy is covered when a later merge_check receipt passed
        # the same command for the same subtask on the files now on disk (docs/parallel-and-sandbox.md).
        rechecked = {
            (r.subtask_id, r.command): r.seq
            for r in receipts
            if r.kind == "merge_check" and r.state == PASSED and current is not None and r.tree_hash == current
        }
        for r in receipts:
            problems = []
            if body_hash(r.body()) != r.receipt_hash:
                problems.append("the stored fields do not match the receipt hash")
            if not hmac.compare_digest(self._mac(r.receipt_hash), r.mac):
                problems.append("the HMAC does not match")
            if r.prev_hash != prev or r.seq != expected_seq:
                problems.append("the chain is broken (a receipt before it was removed, added or changed)")
            if problems:
                status, reason = TAMPERED, "; ".join(problems)
            elif current is None:
                status, reason = VALID, "record intact; tree not checked (no workspace)"
            elif (
                r.tree_hash is not None
                and r.tree_hash != current
                and rechecked.get((r.subtask_id, r.command), 0) > r.seq
            ):
                status, reason = (
                    VALID,
                    (
                        f"ran in an isolated copy; receipt {rechecked[(r.subtask_id, r.command)]} "
                        "re-ran it on the merged files"
                    ),
                )
            elif r.tree_hash is not None and r.tree_hash != current:
                status, reason = STALE, "files changed since this check ran"
            else:
                status, reason = VALID, "record intact; the tree is the one that was checked"
            out.append({**r.summary(), "subtask_id": r.subtask_id, "status": status, "reason": reason})
            prev, expected_seq = r.receipt_hash, r.seq + 1
        return out


# ---------------------------------------------------------------- recording reviewer commands

_EXIT_RE = re.compile(r"^exit code (-?\d+)")
_TIMEOUT_RE = re.compile(r"^timed out")


def classify_tool_error(message: str) -> str:
    """State for a run_command that raised: policy stopped it (blocked) or it could not run (not_executed)."""
    text = message.lower()
    if text.startswith(("command refused", "edited command refused", "command not run")):
        return BLOCKED
    return NOT_EXECUTED


@dataclass
class PendingCheck:
    command: str
    state: str
    exit_code: int | None
    reason: str
    output: str
    started_at: float
    finished_at: float
    tree: str


def record_commands(
    toolset: ToolSet,
    root: str | Path,
    pending: list[PendingCheck],
    clock: Callable[[], float] = time.time,
    replace: Mapping[str, str | None] | None = None,
) -> ToolSet:
    """Wrap run_command of a tool set so that every call is collected in `pending` with its state.

    `replace` goes to tree_hash: reviewer-only files count as the worker's version of their path."""
    tool = toolset.tools.get("run_command")
    if tool is None:
        return toolset
    inner = tool.handler

    def handler(args: dict[str, Any]) -> str:
        command = str(args.get("command", ""))
        tree = tree_hash(root, replace)
        start = clock()
        try:
            text = inner(args)
        except ToolError as exc:
            pending.append(
                PendingCheck(command, classify_tool_error(str(exc)), None, str(exc), str(exc), start, clock(), tree)
            )
            raise
        lines = text.splitlines()
        head = lines[1] if len(lines) > 1 else ""
        match = _EXIT_RE.match(head)
        if match:
            code = int(match.group(1))
            state, reason = (PASSED, "") if code == 0 else (FAILED, f"exit code {code}")
        elif _TIMEOUT_RE.match(head):
            code, state, reason = None, NOT_EXECUTED, head
        else:
            code, state, reason = None, NOT_EXECUTED, "the command result could not be read"
        pending.append(PendingCheck(command, state, code, reason, text, start, clock(), tree))
        return text

    toolset.tools["run_command"] = dataclasses.replace(tool, handler=handler)
    return toolset


# ---------------------------------------------------------------- command done criteria

_BACKTICK_RE = re.compile(r"^\s*`([^`]+)`\s+exits\s+0\s*\.?\s*$", re.IGNORECASE)
_PLAIN_RE = re.compile(r"^\s*([^`]+?)\s+exits\s+0\s*\.?\s*$", re.IGNORECASE)


def criterion_command(criterion: str) -> str | None:
    """The command of a command-type done criterion ("`cmd` exits 0" or "cmd exits 0"), else None."""
    match = _BACKTICK_RE.match(criterion) or _PLAIN_RE.match(criterion)
    return match.group(1).strip() if match else None


def quoted_criterion_command(criterion: str) -> str | None:
    """The command of a criterion written as "`cmd` exits 0" only. The unquoted form can be read out of plain
    prose that happens to end in "exits 0", so it is not used where the command must be exact."""
    match = _BACKTICK_RE.match(criterion)
    return match.group(1).strip() if match else None
