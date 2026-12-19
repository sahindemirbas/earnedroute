"""Run state for `earnedroute resume`: what a stopped run needs to continue.

At run start the job, a hash of the roster and of the policy, the working copy
location and the iteration cap are stored. After each finished subtask its full
result and the tree hash of the working copy are stored. A resumed run reloads
the subtasks that finished with a usable result and runs the rest.

Guards (ResumeRefused carries the message):

- a completed run is not resumed
- a changed roster or policy is refused unless allow_config_change is set
- a workspace run needs its working copy, and its tree must match the hash
  recorded after the last finished subtask unless accept_workspace_changes is set
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .planner import Document, Job, Subtask
from .receipts import tree_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS run_state (
    run_id TEXT PRIMARY KEY,
    job_json TEXT NOT NULL,
    roster_hash TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    max_iterations INTEGER,
    workspace TEXT,
    workspace_source TEXT,
    in_place INTEGER NOT NULL DEFAULT 0,
    before_json TEXT,
    plan_json TEXT,
    plan_source TEXT,
    tree_hash TEXT
);
CREATE TABLE IF NOT EXISTS subtask_state (
    run_id TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    tree_hash TEXT,
    PRIMARY KEY (run_id, subtask_id)
);
"""

_TUPLE_FIELDS = ("depends_on", "checks", "done_criteria")


class ResumeRefused(Exception):
    """The run cannot be resumed as asked; the message says why and what flag overrides it."""


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


def _default(value: Any) -> Any:
    if isinstance(value, (set, frozenset)):
        return sorted(str(v) for v in value)
    return str(value)


def config_hash(obj: Any) -> str:
    """Stable hash of a roster or policy dataclass."""
    data = asdict(obj) if dataclasses.is_dataclass(obj) and not isinstance(obj, type) else repr(obj)
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=_default).encode()).hexdigest()


def job_to_json(job: Job) -> str:
    return json.dumps(asdict(job), sort_keys=True, default=_default)


def subtask_from_dict(data: dict[str, Any]) -> Subtask:
    known = {f.name for f in dataclasses.fields(Subtask)}
    values = {k: v for k, v in data.items() if k in known}
    for name in _TUPLE_FIELDS:
        if name in values:
            values[name] = tuple(values[name] or ())
    return Subtask(**values)


def job_from_json(text: str) -> Job:
    data = json.loads(text)
    return Job(
        name=data["name"],
        goal=data["goal"],
        subtasks=tuple(subtask_from_dict(s) for s in data.get("subtasks") or ()),
        budget_usd=data.get("budget_usd"),
        max_iterations=data.get("max_iterations"),
        documents=tuple(Document(**d) for d in data.get("documents") or ()),
        task_type=data.get("task_type"),
        workspace=data.get("workspace"),
    )


@dataclass
class RunState:
    run_id: str
    job: Job
    roster_hash: str
    policy_hash: str
    max_iterations: int | None
    workspace: str | None
    workspace_source: str | None
    in_place: bool
    before: dict[str, str]
    plan: list[Subtask] | None
    plan_source: str | None
    tree_hash: str | None
    results: dict[str, dict[str, Any]] = field(default_factory=dict)  # finished subtask results


class RunStateStore:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        ensure_schema(conn)

    def start(
        self,
        run_id: str,
        job: Job,
        roster_hash: str,
        policy_hash: str,
        max_iterations: int | None,
        workspace: str | None,
        workspace_source: str | None,
        in_place: bool,
        before: dict[str, str] | None,
    ) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO run_state (run_id, job_json, roster_hash, policy_hash, max_iterations, workspace, "
            "workspace_source, in_place, before_json, tree_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                job_to_json(job),
                roster_hash,
                policy_hash,
                max_iterations,
                workspace,
                workspace_source,
                int(in_place),
                json.dumps(before or {}),
                tree_hash(workspace) if workspace else None,
            ),
        )
        self.conn.commit()

    def save_plan(self, run_id: str, plan: list[Subtask], plan_source: str) -> None:
        self.conn.execute(
            "UPDATE run_state SET plan_json = ?, plan_source = ? WHERE run_id = ?",
            (json.dumps([asdict(s) for s in plan], default=_default), plan_source, run_id),
        )
        self.conn.commit()

    def finish_subtask(self, run_id: str, result: dict[str, Any], workspace: str | None) -> None:
        tree = tree_hash(workspace) if workspace else None
        self.conn.execute(
            "INSERT OR REPLACE INTO subtask_state (run_id, subtask_id, result_json, tree_hash) VALUES (?, ?, ?, ?)",
            (run_id, result["subtask_id"], json.dumps(result, default=_default), tree),
        )
        self.conn.execute("UPDATE run_state SET tree_hash = ? WHERE run_id = ?", (tree, run_id))
        self.conn.commit()

    def load(self, run_id: str) -> RunState | None:
        row = self.conn.execute("SELECT * FROM run_state WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        row = dict(row)  # Memory sets sqlite3.Row as the row factory
        plan = [subtask_from_dict(s) for s in json.loads(row["plan_json"])] if row["plan_json"] else None
        results = {
            r[0]: json.loads(r[1])
            for r in self.conn.execute("SELECT subtask_id, result_json FROM subtask_state WHERE run_id = ?", (run_id,))
        }
        return RunState(
            run_id,
            job_from_json(row["job_json"]),
            row["roster_hash"],
            row["policy_hash"],
            row["max_iterations"],
            row["workspace"],
            row["workspace_source"],
            bool(row["in_place"]),
            json.loads(row["before_json"] or "{}"),
            plan,
            row["plan_source"],
            row["tree_hash"],
            results,
        )


def check_resumable(
    state: RunState | None,
    run: dict[str, Any] | None,
    *,
    roster_hash: str,
    policy_hash: str,
    allow_config_change: bool = False,
    accept_workspace_changes: bool = False,
) -> list[str]:
    """Apply the resume guards. Returns warnings to keep in the run notes; raises ResumeRefused."""
    if run is None:
        raise ResumeRefused("run not found in this database")
    if state is None:
        raise ResumeRefused("this run has no stored state (it was started by an older version); it cannot be resumed")
    if run["status"] == "completed":
        raise ResumeRefused("the run completed; there is nothing to resume")
    warnings = []
    if run["status"] == "running":  # no final record: the process was killed (SIGKILL, power loss, crash)
        warnings.append(
            "the earlier process did not finish cleanly (the run was still marked running); "
            "subtasks without a stored result restart from their beginning"
        )
    changed = [
        name
        for name, old, new in (("roster", state.roster_hash, roster_hash), ("policy", state.policy_hash, policy_hash))
        if old != new
    ]
    if changed:
        what = " and ".join(changed)
        if not allow_config_change:
            raise ResumeRefused(
                f"the {what} changed since the run started; use the same files, or pass "
                "--allow-config-change to continue with the current ones"
            )
        warnings.append(f"resumed with a changed {what} (--allow-config-change)")
    if state.workspace is not None:
        if not Path(state.workspace).is_dir():
            raise ResumeRefused(f"the working copy {state.workspace} is gone; the run cannot be resumed")
        if state.tree_hash is not None and tree_hash(state.workspace) != state.tree_hash:
            if not accept_workspace_changes:
                raise ResumeRefused(
                    f"files in {state.workspace} changed since the last finished subtask; pass "
                    "--accept-workspace-changes to continue on the changed files"
                )
            warnings.append("resumed on a working copy that changed since the run stopped (--accept-workspace-changes)")
    return warnings
