"""Job loading and task decomposition.

Two planners share the PlannerProtocol interface:

- Planner validates the subtasks declared in a job file and orders them so
  that every subtask runs after its dependencies.
- ModelPlanner is used when a job states only a goal. It asks a routed model
  for a JSON plan, validates that plan strictly, retries once with the error
  message, and raises PlanningError instead of running a broken plan.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from .router import threshold_for

TOOL_CAPABILITY = "tool"
PLANNING_CAPABILITY = "planning"
PLAN_MARKER = "earnedroute-plan-request/v1"
PLAN_FIELDS = ("id", "prompt", "capability", "difficulty", "depends_on", "action")
DIFFICULTY_LEVELS = ("low", "medium", "high")
DOCUMENT_PREVIEW_CHARS = 800

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


class JobError(ValueError):
    """The job definition or its plan is invalid."""


class PlanValidationError(JobError):
    """A model-proposed plan failed validation."""


class PlanningError(JobError):
    """The model planner could not produce a valid plan."""


@dataclass(frozen=True)
class Document:
    """An input document attached to a job (plain text, CSV, JSON and so on)."""

    name: str
    content: str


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
    tool: str | None = None  # set for deterministic tool steps that call no model


@dataclass(frozen=True)
class Job:
    name: str
    goal: str
    subtasks: tuple[Subtask, ...] = ()
    budget_usd: float | None = None
    max_iterations: int | None = None
    documents: tuple[Document, ...] = ()


def _parse_subtask(entry: Any, index: int) -> Subtask:
    if not isinstance(entry, dict):
        raise JobError(f"subtasks[{index}] must be a mapping")
    tool = entry.get("tool")
    if tool is not None and (not isinstance(tool, str) or not tool):
        raise JobError(f"subtasks[{index}]: 'tool' must be a name")
    required = ("id",) if tool else ("id", "prompt", "capability")
    for key in required:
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
        prompt=str(entry.get("prompt", "")),
        capability=str(entry.get("capability", TOOL_CAPABILITY if tool else "")),
        difficulty=entry.get("difficulty", "medium"),
        depends_on=tuple(depends),
        action=str(entry.get("action", "tool" if tool else "generate")),
        payload=dict(payload),
        max_tokens=max_tokens,
        tool=tool,
    )


def _parse_documents(raw: Any, base_dir: Path | None) -> tuple[Document, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise JobError("'documents' must be a list")
    docs: list[Document] = []
    for index, entry in enumerate(raw):
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            raise JobError(f"documents[{index}] must be a path or a mapping")
        if "content" in entry:
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise JobError(f"documents[{index}]: inline documents need a 'name'")
            docs.append(Document(name, str(entry["content"])))
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise JobError(f"documents[{index}]: 'path' or 'content' is required")
        full = Path(path) if base_dir is None else base_dir / path
        try:
            content = full.read_text(encoding="utf-8")
        except OSError as exc:
            raise JobError(f"documents[{index}]: cannot read {path}: {exc.strerror}") from exc
        docs.append(Document(str(entry.get("name") or Path(path).name), content))
    names = [d.name for d in docs]
    if len(set(names)) != len(names):
        raise JobError("document names must be unique")
    return tuple(docs)


def parse_job(data: Any, base_dir: str | Path | None = None) -> Job:
    """Build a Job from decoded YAML. Document paths resolve against base_dir."""
    if not isinstance(data, dict):
        raise JobError("job must be a mapping")
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise JobError("job 'name' is required")
    goal = str(data.get("goal") or "")
    raw = data.get("subtasks")
    if raw is None or raw == []:
        if not goal.strip():
            raise JobError("job needs either a 'subtasks' list or a 'goal' for the model planner")
        raw = []
    elif not isinstance(raw, list):
        raise JobError("'subtasks' must be a list")
    budget = data.get("budget_usd")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
        raise JobError("budget_usd must be a non-negative number")
    max_iter = data.get("max_iterations")
    if max_iter is not None and (isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1):
        raise JobError("max_iterations must be a positive integer")
    return Job(
        name=name,
        goal=goal,
        subtasks=tuple(_parse_subtask(entry, i) for i, entry in enumerate(raw)),
        budget_usd=None if budget is None else float(budget),
        max_iterations=max_iter,
        documents=_parse_documents(data.get("documents"), None if base_dir is None else Path(base_dir)),
    )


def load_job(path: str | Path) -> Job:
    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise JobError(f"{path}: invalid YAML: {exc}") from exc
    return parse_job(data, base_dir=Path(path).parent)


class PlannerProtocol(Protocol):
    def plan(self, job: Job) -> list[Subtask]: ...


def order_subtasks(subtasks: Iterable[Subtask], capabilities: Iterable[str] | None = None) -> list[Subtask]:
    """Validate ids, capabilities, difficulties and dependencies, then order the subtasks."""
    items = list(subtasks)
    caps = None if capabilities is None else set(capabilities)
    by_id: dict[str, Subtask] = {}
    for subtask in items:
        if subtask.id in by_id:
            raise JobError(f"duplicate subtask id '{subtask.id}'")
        by_id[subtask.id] = subtask
    for subtask in items:
        if subtask.tool is None and caps is not None and subtask.capability not in caps:
            raise JobError(f"subtask '{subtask.id}': capability '{subtask.capability}' is not in the matrix")
        try:
            threshold_for(subtask.difficulty)
        except ValueError as exc:
            raise JobError(f"subtask '{subtask.id}': {exc}") from exc
        for dep in subtask.depends_on:
            if dep == subtask.id:
                raise JobError(f"subtask '{subtask.id}' depends on itself")
            if dep not in by_id:
                raise JobError(f"subtask '{subtask.id}' depends on unknown subtask '{dep}'")

    ordered: list[Subtask] = []
    done: set[str] = set()
    pending = list(items)
    while pending:
        ready = [s for s in pending if all(d in done for d in s.depends_on)]
        if not ready:
            raise JobError(f"dependency cycle among subtasks: {', '.join(s.id for s in pending)}")
        nxt = ready[0]
        ordered.append(nxt)
        done.add(nxt.id)
        pending.remove(nxt)
    return ordered


class Planner:
    """Validate a declared plan and return subtasks in dependency order."""

    def __init__(self, capabilities: Iterable[str] | None = None) -> None:
        self.capabilities = None if capabilities is None else set(capabilities)

    def plan(self, job: Job) -> list[Subtask]:
        if not job.subtasks:
            raise JobError("job has no declared subtasks; use the model planner")
        return order_subtasks(job.subtasks, self.capabilities)


# Model planner


def build_planning_prompt(job: Job, capabilities: Iterable[str], max_subtasks: int) -> str:
    lines = [
        f"Planning request ({PLAN_MARKER}).",
        "Split the goal below into a short sequence of subtasks that other models will carry out.",
        "Return only a JSON object of this form, with no text before or after it:",
        '{"subtasks": [{"id": "step_one", "prompt": "...", "capability": "...", '
        '"difficulty": "low", "depends_on": [], "action": "generate"}]}',
        f"Capabilities: {', '.join(capabilities)}",
        f"Maximum subtasks: {max_subtasks}",
        "Rules: difficulty is low, medium or high; depends_on lists ids of other subtasks; "
        "action is 'generate' unless the step has an outside effect; use no other fields.",
        "",
        f"Goal: {' '.join(job.goal.split())}",
    ]
    if job.documents:
        lines.append("")
        lines.append("Input documents (subtasks without dependencies receive their full text):")
        for doc in job.documents:
            preview = doc.content[:DOCUMENT_PREVIEW_CHARS]
            lines.append(f"[{doc.name}]\n{preview}")
    return "\n".join(lines)


def build_plan_retry_prompt(original: str, reply: str, error: str) -> str:
    return (
        f"{original}\n\nYour previous reply was rejected: {error}\n"
        f"Previous reply (truncated): {reply[:400]}\n"
        "Return only the corrected JSON object."
    )


def extract_json_object(text: str) -> Any:
    """Parse the JSON object in a reply, tolerating a surrounding code fence."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    start, end = stripped.find("{"), stripped.rfind("}")
    if start == -1 or end <= start:
        raise PlanValidationError("reply does not contain a JSON object")
    try:
        return json.loads(stripped[start : end + 1])
    except ValueError as exc:
        raise PlanValidationError(f"plan is not valid JSON: {exc}") from exc


def _difficulty(value: Any, where: str, errors: list[str]) -> str | float:
    if isinstance(value, str) and value in DIFFICULTY_LEVELS:
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        if 0.0 <= value <= 1.0:
            return float(value)
    errors.append(f"{where}: difficulty must be one of {DIFFICULTY_LEVELS} or a number from 0 to 1")
    return "medium"


def parse_plan(text: str, capabilities: Iterable[str], max_subtasks: int) -> list[Subtask]:
    """Strictly validate a model's JSON plan and return it in dependency order."""
    caps = list(capabilities)
    data = extract_json_object(text)
    if not isinstance(data, dict) or set(data) != {"subtasks"}:
        raise PlanValidationError("plan must be an object with exactly one field, 'subtasks'")
    raw = data["subtasks"]
    if not isinstance(raw, list) or not raw:
        raise PlanValidationError("'subtasks' must be a non-empty list")
    if len(raw) > max_subtasks:
        raise PlanValidationError(f"plan has {len(raw)} subtasks, the limit is {max_subtasks}")
    errors: list[str] = []
    subtasks: list[Subtask] = []
    for index, entry in enumerate(raw):
        where = f"subtasks[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be an object")
            continue
        unknown = sorted(set(entry) - set(PLAN_FIELDS))
        if unknown:
            errors.append(f"{where}: unknown fields {unknown}")
        sid = entry.get("id")
        if not isinstance(sid, str) or not _ID_RE.match(sid):
            errors.append(f"{where}: id must be a short identifier")
            sid = f"invalid_{index}"
        prompt = entry.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            errors.append(f"{where}: prompt must be a non-empty string")
            prompt = ""
        cap = entry.get("capability")
        if cap not in caps:
            errors.append(f"{where}: capability {cap!r} is not one of {caps}")
        difficulty = _difficulty(entry.get("difficulty", "medium"), where, errors)
        deps = entry.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            errors.append(f"{where}: depends_on must be a list of ids")
            deps = []
        action = entry.get("action", "generate")
        if not isinstance(action, str) or not _ACTION_RE.match(action):
            errors.append(f"{where}: action must be a lower case identifier")
            action = "generate"
        subtasks.append(
            Subtask(id=sid, prompt=prompt, capability=str(cap), difficulty=difficulty,
                    depends_on=tuple(deps), action=action)
        )
    if errors:
        raise PlanValidationError("; ".join(errors))
    try:
        return order_subtasks(subtasks, caps)
    except PlanValidationError:
        raise
    except JobError as exc:
        raise PlanValidationError(str(exc)) from exc


class ModelPlanner:
    """Ask a model for a plan through `complete(prompt) -> reply text`.

    The caller supplies `complete`, which is where routing, budget accounting
    and audit logging happen. Planning never routes subtasks to the
    planning capability itself.
    """

    def __init__(
        self,
        complete: Callable[[str], str],
        capabilities: Iterable[str],
        *,
        max_subtasks: int = 8,
        max_attempts: int = 2,
        on_rejected: Callable[[int, str, str], None] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.complete = complete
        self.capabilities = [c for c in capabilities if c != PLANNING_CAPABILITY]
        self.max_subtasks = max_subtasks
        self.max_attempts = max_attempts
        self.on_rejected = on_rejected

    def plan(self, job: Job) -> list[Subtask]:
        if not job.goal.strip():
            raise PlanningError("the model planner needs a goal")
        original = build_planning_prompt(job, self.capabilities, self.max_subtasks)
        prompt = original
        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            reply = self.complete(prompt)
            try:
                return parse_plan(reply, self.capabilities, self.max_subtasks)
            except PlanValidationError as exc:
                last_error = str(exc)
                if self.on_rejected is not None:
                    self.on_rejected(attempt, last_error, reply)
                prompt = build_plan_retry_prompt(original, reply, last_error)
        raise PlanningError(f"model plan rejected after {self.max_attempts} attempts: {last_error}")
