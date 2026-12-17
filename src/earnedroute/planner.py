"""Job loading and task decomposition.

In this phase the decomposition is declared in the job file: each subtask
names its capability, difficulty, dependencies and action type. The planner
validates the plan and orders it so that every subtask runs after its
dependencies (stable topological order, declaration order breaks ties).
A model-driven planner can implement the same `plan(job)` method later.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from .router import threshold_for


class JobError(ValueError):
    """The job definition or its plan is invalid."""


@dataclass(frozen=True)
class Subtask:
    id: str
    prompt: str
    capability: str
    difficulty: str | float = "medium"
    depends_on: tuple[str, ...] = ()
    action: str = "generate"
    payload: dict[str, Any] = field(default_factory=dict)
    max_tokens: int = 400


@dataclass(frozen=True)
class Job:
    name: str
    goal: str
    subtasks: tuple[Subtask, ...]
    budget_usd: float | None = None
    max_iterations: int | None = None


def _parse_subtask(entry: Any, index: int) -> Subtask:
    if not isinstance(entry, dict):
        raise JobError(f"subtasks[{index}] must be a mapping")
    for key in ("id", "prompt", "capability"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise JobError(f"subtasks[{index}]: '{key}' is required")
    depends = entry.get("depends_on") or []
    if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends):
        raise JobError(f"subtask '{entry['id']}': depends_on must be a list of ids")
    payload = entry.get("payload") or {}
    if not isinstance(payload, dict):
        raise JobError(f"subtask '{entry['id']}': payload must be a mapping")
    max_tokens = entry.get("max_tokens", 400)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise JobError(f"subtask '{entry['id']}': max_tokens must be a positive integer")
    return Subtask(
        id=entry["id"],
        prompt=entry["prompt"],
        capability=entry["capability"],
        difficulty=entry.get("difficulty", "medium"),
        depends_on=tuple(depends),
        action=str(entry.get("action", "generate")),
        payload=dict(payload),
        max_tokens=max_tokens,
    )


def parse_job(data: Any) -> Job:
    if not isinstance(data, dict):
        raise JobError("job must be a mapping")
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise JobError("job 'name' is required")
    raw = data.get("subtasks")
    if not isinstance(raw, list) or not raw:
        raise JobError("job needs a non-empty 'subtasks' list")
    budget = data.get("budget_usd")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
        raise JobError("budget_usd must be a non-negative number")
    max_iter = data.get("max_iterations")
    if max_iter is not None and (isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1):
        raise JobError("max_iterations must be a positive integer")
    return Job(
        name=name,
        goal=str(data.get("goal", "")),
        subtasks=tuple(_parse_subtask(entry, i) for i, entry in enumerate(raw)),
        budget_usd=None if budget is None else float(budget),
        max_iterations=max_iter,
    )


def load_job(path: str | Path) -> Job:
    with open(path, encoding="utf-8") as handle:
        try:
            return parse_job(yaml.safe_load(handle))
        except yaml.YAMLError as exc:
            raise JobError(f"{path}: invalid YAML: {exc}") from exc


class PlannerProtocol(Protocol):
    def plan(self, job: Job) -> list[Subtask]: ...


class Planner:
    """Validate a declared plan and return subtasks in dependency order."""

    def __init__(self, capabilities: Iterable[str] | None = None) -> None:
        self.capabilities = None if capabilities is None else set(capabilities)

    def plan(self, job: Job) -> list[Subtask]:
        by_id: dict[str, Subtask] = {}
        for subtask in job.subtasks:
            if subtask.id in by_id:
                raise JobError(f"duplicate subtask id '{subtask.id}'")
            by_id[subtask.id] = subtask
        for subtask in job.subtasks:
            if self.capabilities is not None and subtask.capability not in self.capabilities:
                raise JobError(
                    f"subtask '{subtask.id}': capability '{subtask.capability}' is not in the matrix"
                )
            try:
                threshold_for(subtask.difficulty)
            except ValueError as exc:
                raise JobError(f"subtask '{subtask.id}': {exc}") from exc
            for dep in subtask.depends_on:
                if dep not in by_id:
                    raise JobError(f"subtask '{subtask.id}' depends on unknown subtask '{dep}'")
                if dep == subtask.id:
                    raise JobError(f"subtask '{subtask.id}' depends on itself")

        ordered: list[Subtask] = []
        done: set[str] = set()
        pending = list(job.subtasks)
        while pending:
            ready = [s for s in pending if all(d in done for d in s.depends_on)]
            if not ready:
                ids = ", ".join(s.id for s in pending)
                raise JobError(f"dependency cycle among subtasks: {ids}")
            nxt = ready[0]
            ordered.append(nxt)
            done.add(nxt.id)
            pending.remove(nxt)
        return ordered
