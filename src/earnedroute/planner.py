"""Job loading, the subtask model and the orchestrator model's assignment plan.

A job either declares its subtasks or states only a goal.

- Declared subtasks are validated and put in dependency order. A subtask may
  name a route; if it does not, the deterministic fallback in selection.py
  picks the roster default for its task type.
- For a goal-only job the orchestrator model (a strong route named in the
  roster) splits the goal into subtasks and assigns each one a task type, a
  route, a self-contained brief and a one-line reason. It does not do the
  work. AssignmentPlanner validates that plan strictly against the roster and
  the ledger, retries once with the error message, then fails clearly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from .roles import LEVELS
from .selection import RouteSelector
from .workcopy import check_reviewer_path

TOOL_TASK_TYPE = "tool"
PLAN_MARKER = "earnedroute-assignment-request/v2"
PLAN_FIELDS = (
    "id",
    "task_type",
    "route",
    "brief",
    "reason",
    "depends_on",
    "action",
    "max_tokens",
    "mode",
    "risk",
    "security",
)
BRIEF_FIELDS = ("goal", "context", "done_criteria")
AGENT_MODE = "agent"  # the worker is a tool-using agent in the job's workspace
CALL_MODE = "call"  # the worker is one model call that returns text
MODES = (AGENT_MODE, CALL_MODE)
MAX_DONE_CRITERIA = 8
DEFAULT_SUBTASK_MAX_TOKENS = 1500  # output limit of a subtask that does not set one
PLAN_MIN_MAX_TOKENS = 100  # range the orchestrator model may choose per subtask
PLAN_MAX_MAX_TOKENS = 4000
DOCUMENT_PREVIEW_CHARS = 800
DOCUMENT_CONTEXT_CHARS = 6000  # characters of each document a root subtask receives

_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


class JobError(ValueError):
    """The job definition or its plan is invalid."""


class PlanValidationError(JobError):
    """An orchestrator-proposed plan failed validation."""


class PlanningError(JobError):
    """The orchestrator model could not produce a valid plan."""


@dataclass(frozen=True)
class Document:
    """An input document attached to a job (plain text, CSV, JSON and so on)."""

    name: str
    content: str


@dataclass(frozen=True)
class Subtask:
    id: str
    prompt: str  # the brief the worker receives
    task_type: str
    depends_on: tuple[str, ...] = ()
    action: str = "generate"
    payload: dict[str, Any] = field(default_factory=dict)
    max_tokens: int = DEFAULT_SUBTASK_MAX_TOKENS
    tool: str | None = None  # set for deterministic tool steps that call no model
    route: str | None = None  # assigned or declared route; None means use the fallback
    reason: str = ""  # one-line reason for the assignment
    checks: tuple[str, ...] = ()  # deterministic check functions run before the model review
    mode: str | None = None  # agent or call; None means agent in a workspace job, call otherwise
    context: str = ""  # brief context for agent workers
    done_criteria: tuple[str, ...] = ()  # checkable conditions the reviewer verifies
    risk: str | None = None  # low, medium or high; None means derived by rules (roles.assess_risk)
    security: bool | None = None  # true runs the security reviewer as well; None means derived
    # Files written into the reviewer's throwaway copy only, never into the worker's copy and never merged back:
    # workspace-relative path to text, e.g. acceptance tests the worker must not see (docs/receipts-and-resume.md).
    reviewer_files: dict[str, str] = field(default_factory=dict)

    def effective_mode(self, workspace: bool) -> str:
        if self.tool is not None or not workspace:
            return CALL_MODE
        return self.mode or AGENT_MODE


@dataclass(frozen=True)
class Job:
    name: str
    goal: str
    subtasks: tuple[Subtask, ...] = ()
    budget_usd: float | None = None
    max_iterations: int | None = None
    documents: tuple[Document, ...] = ()
    task_type: str | None = None  # goal-only jobs: task type for the fallback single subtask
    workspace: str | None = None  # folder agent workers work in; None keeps the single-call path


def _names(value: Any, what: str, sid: str) -> tuple[str, ...]:
    value = value or []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise JobError(f"subtask '{sid}': {what} must be a list of names")
    return tuple(value)


def _parse_subtask(entry: Any, index: int, base_dir: Path | None = None) -> Subtask:
    if not isinstance(entry, dict):
        raise JobError(f"subtasks[{index}] must be a mapping")
    tool = entry.get("tool")
    if tool is not None and (not isinstance(tool, str) or not tool):
        raise JobError(f"subtasks[{index}]: 'tool' must be a name")
    required = ("id",) if tool else ("id", "prompt", "task_type")
    for key in required:
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise JobError(f"subtasks[{index}]: '{key}' is required")
    sid = entry["id"]
    payload = entry.get("payload") or {}
    if not isinstance(payload, dict):
        raise JobError(f"subtask '{sid}': payload must be a mapping")
    max_tokens = entry.get("max_tokens", DEFAULT_SUBTASK_MAX_TOKENS)
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise JobError(f"subtask '{sid}': max_tokens must be a positive integer")
    route = entry.get("route")
    if route is not None and (not isinstance(route, str) or not route):
        raise JobError(f"subtask '{sid}': route must be a route name")
    mode = entry.get("mode")
    if mode is not None and mode not in MODES:
        raise JobError(f"subtask '{sid}': mode must be one of {', '.join(MODES)}")
    context = entry.get("context", "")
    if not isinstance(context, str):
        raise JobError(f"subtask '{sid}': context must be text")
    risk = entry.get("risk")
    if risk is not None and risk not in LEVELS:
        raise JobError(f"subtask '{sid}': risk must be one of {', '.join(LEVELS)}")
    security = entry.get("security")
    if security is not None and not isinstance(security, bool):
        raise JobError(f"subtask '{sid}': security must be true or false")
    reviewer_files: dict[str, str] = {}
    for doc in _parse_documents(entry.get("reviewer_files"), base_dir, f"subtask '{sid}': reviewer_files"):
        try:
            reviewer_files[check_reviewer_path(doc.name)] = doc.content
        except ValueError as exc:
            raise JobError(f"subtask '{sid}': {exc}") from exc
    return Subtask(
        reviewer_files=reviewer_files,
        risk=risk,
        security=security,
        id=sid,
        prompt=str(entry.get("prompt", "")),
        mode=mode,
        context=context,
        done_criteria=_names(entry.get("done"), "done", sid),
        task_type=str(entry.get("task_type", TOOL_TASK_TYPE if tool else "")),
        depends_on=_names(entry.get("depends_on"), "depends_on", sid),
        action=str(entry.get("action", "tool" if tool else "generate")),
        payload=dict(payload),
        max_tokens=max_tokens,
        tool=tool,
        route=route,
        reason=str(entry.get("reason", "")),
        checks=_names(entry.get("checks"), "checks", sid),
    )


def _parse_documents(raw: Any, base_dir: Path | None, what: str = "documents") -> tuple[Document, ...]:
    """Documents and reviewer-only files: a path (read relative to base_dir; name defaults to the file name)
    or an inline mapping with name and content."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise JobError(f"'{what}' must be a list")
    docs: list[Document] = []
    for index, entry in enumerate(raw):
        if isinstance(entry, str):
            entry = {"path": entry}
        if not isinstance(entry, dict):
            raise JobError(f"{what}[{index}] must be a path or a mapping")
        if "content" in entry:
            name = entry.get("name")
            if not isinstance(name, str) or not name:
                raise JobError(f"{what}[{index}]: inline documents need a 'name'")
            docs.append(Document(name, str(entry["content"])))
            continue
        path = entry.get("path")
        if not isinstance(path, str) or not path:
            raise JobError(f"{what}[{index}]: 'path' or 'content' is required")
        full = Path(path) if base_dir is None else base_dir / path
        try:
            content = full.read_text(encoding="utf-8")
        except OSError as exc:
            raise JobError(f"{what}[{index}]: cannot read {path}: {exc.strerror}") from exc
        docs.append(Document(str(entry.get("name") or Path(path).name), content))
    names = [d.name for d in docs]
    if len(set(names)) != len(names):
        raise JobError(f"{what}: names must be unique")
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
            raise JobError("job needs either a 'subtasks' list or a 'goal' for the orchestrator model")
        raw = []
    elif not isinstance(raw, list):
        raise JobError("'subtasks' must be a list")
    budget = data.get("budget_usd")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
        raise JobError("budget_usd must be a non-negative number")
    max_iter = data.get("max_iterations")
    if max_iter is not None and (isinstance(max_iter, bool) or not isinstance(max_iter, int) or max_iter < 1):
        raise JobError("max_iterations must be a positive integer")
    task_type = data.get("task_type")
    if task_type is not None and (not isinstance(task_type, str) or not task_type):
        raise JobError("task_type must be a task type name")
    workspace = data.get("workspace")
    if workspace is not None:
        if not isinstance(workspace, str) or not workspace.strip():
            raise JobError("workspace must be a folder path")
        if base_dir is not None and not Path(workspace).is_absolute():
            workspace = str(Path(base_dir) / workspace)
    return Job(
        name=name,
        goal=goal,
        subtasks=tuple(
            _parse_subtask(entry, i, None if base_dir is None else Path(base_dir)) for i, entry in enumerate(raw)
        ),
        budget_usd=None if budget is None else float(budget),
        max_iterations=max_iter,
        documents=_parse_documents(data.get("documents"), None if base_dir is None else Path(base_dir)),
        task_type=task_type,
        workspace=workspace,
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


def order_subtasks(subtasks: Iterable[Subtask], task_types: Iterable[str] | None = None) -> list[Subtask]:
    """Validate ids, task types and dependencies, then order the subtasks."""
    items = list(subtasks)
    known = None if task_types is None else set(task_types)
    by_id: dict[str, Subtask] = {}
    for subtask in items:
        if subtask.id in by_id:
            raise JobError(f"duplicate subtask id '{subtask.id}'")
        by_id[subtask.id] = subtask
    for subtask in items:
        if subtask.tool is None and known is not None and subtask.task_type not in known:
            raise JobError(f"subtask '{subtask.id}': task type '{subtask.task_type}' is not in the roster")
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

    def __init__(self, task_types: Iterable[str] | None = None) -> None:
        self.task_types = None if task_types is None else set(task_types)

    def plan(self, job: Job) -> list[Subtask]:
        if not job.subtasks:
            raise JobError("job has no declared subtasks; use the orchestrator model")
        return order_subtasks(job.subtasks, self.task_types)


# Orchestrator model assignment


def roster_lines(selector: RouteSelector) -> list[str]:
    """One block per usable route, as the orchestrator model reads it."""
    lines = []
    demotions = selector.ledger.demotions() if selector.ledger is not None else {}
    for route in selector.roster.by_tier():
        if not selector.usable(route):
            continue
        demoted = sorted(t for t in demotions.get(route.name, set()) if selector.pins.get(t) != route.name)
        lines.append(f"Route: {route.name}")
        lines.append(
            f"  family: {route.family}; tier: {route.tier}; price in/out per Mtok: "
            f"{route.input_cost_per_mtok:.2f}/{route.output_cost_per_mtok:.2f}"
        )
        lines.append(f"  default for: {', '.join(route.default_for) or 'none'}")
        lines.append(f"  demoted for: {', '.join(demoted) or 'none'}")
        learner = getattr(selector, "learner", None)
        if learner is not None and learner.policy.learned:
            lines.append(f"  successes/outcomes by task type/difficulty: {learner.evidence_line(route.name)}")
        lines.append(f"  use for: {route.use_for}")
        lines.append(f"  avoid: {route.avoid}")
    return lines


def build_assignment_prompt(
    job: Job,
    selector: RouteSelector,
    max_subtasks: int,
    allowed_actions: Iterable[str] = ("generate",),
    workspace_listing: str | None = None,
    ask_risk: bool = False,
) -> str:
    task_types = list(selector.roster.task_types)
    actions = sorted(set(allowed_actions) | {"generate"})
    lines = [
        f"Assignment request ({PLAN_MARKER}).",
        "You are the orchestrator. Do not do the work yourself. Split the goal into a short sequence of",
        "subtasks and assign each one to a route from the roster below. Each brief must be self-contained:",
        "the worker sees only the brief, the input documents (for subtasks without dependencies) and the",
        "outputs of the subtasks it depends on.",
        "Return only a JSON object of this form, with no text before or after it:",
        '{"subtasks": [{"id": "step_one", "task_type": "extraction", "route": "route-name", '
        '"brief": "...", "reason": "one line", "depends_on": [], "action": "generate", "max_tokens": 800}]}',
        f"Task types: {', '.join(task_types)}",
        f"Allowed actions: {', '.join(actions)}",
        f"Maximum subtasks: {max_subtasks}",
        "Rules: use only routes listed below; never use a route for a task type it is demoted for; "
        "a pinned task type must use its pinned route; "
        "depends_on lists ids of other subtasks; action is 'generate' unless the step has an outside "
        "effect, and must be one of the allowed actions; use no other fields.",
        f"max_tokens is the output limit for the worker: size it to the expected output (a short label or "
        f"a few fields: 200 to 400; a paragraph or an email: 600 to 1000; code or a long document: 1500 to "
        f"{PLAN_MAX_MAX_TOKENS}). Allowed range {PLAN_MIN_MAX_TOKENS} to {PLAN_MAX_MAX_TOKENS}; omit it to use "
        f"{DEFAULT_SUBTASK_MAX_TOKENS}. A reply cut off at the limit is not used.",
    ]
    if workspace_listing is not None:
        lines[1:5] = [
            "You are the orchestrator. Do not do the work yourself. Split the goal into a short sequence of",
            "subtasks and assign each one to a route from the roster below. Workers with mode 'agent' are",
            "tool-using agents: they work in a shared workspace folder (one after another, in dependency",
            "order) and can list, read, search and change files and run allowed commands. Mode 'call' is one",
            "model call that returns text and sees no files; use it only for cheap text steps.",
            "Each brief is an object: goal (what to do), context (what the worker needs to know: files,",
            "conventions), done_criteria (one to " + str(MAX_DONE_CRITERIA) + " conditions a reviewer can check by",
            "reading files or running a command, for example 'python3 -m unittest exits 0').",
            "Every agent subtask is checked afterwards by a separate reviewer agent from another model",
            "family, so do not add a subtask whose only job is to review or verify another subtask.",
        ]
        lines[lines.index("Return only a JSON object of this form, with no text before or after it:") + 1] = (
            '{"subtasks": [{"id": "fix_bug", "task_type": "coding", "route": "route-name", "mode": "agent", '
            '"brief": {"goal": "...", "context": "...", "done_criteria": ["..."]}, "reason": "one line", '
            '"depends_on": []}]}'
        )
    if ask_risk:
        lines.append(
            "Optional fields per subtask: risk ('low', 'medium' or 'high': how much harm a wrong result "
            "would do; review depth follows it) and security (true when the step touches authentication, "
            "secrets, permissions, command execution or file handling; a security reviewer then checks "
            "it too)."
        )
    if selector.pins:
        lines.append(
            "Pinned by the user (use these): " + ", ".join(f"{t} = {r}" for t, r in sorted(selector.pins.items()))
        )
    lines += ["", "Roster:", *roster_lines(selector)]
    if selector.ledger is not None:
        summary = selector.ledger.summary_lines()
        lines += ["", "Outcome ledger (verified results so far):", *(summary or ["(empty)"])]
    lines += ["", f"Goal: {' '.join(job.goal.split())}"]
    if job.documents:
        lines.append("")
        lines.append(
            f"Input documents (subtasks without dependencies receive the first {DOCUMENT_CONTEXT_CHARS} "
            "characters of each):"
        )
        for doc in job.documents:
            lines.append(f"[{doc.name}]\n{doc.content[:DOCUMENT_PREVIEW_CHARS]}")
    if workspace_listing is not None:
        lines += ["", "Workspace listing:", workspace_listing]
    return "\n".join(lines)


def build_plan_retry_prompt(original: str, reply: str, error: str) -> str:
    return (
        f"{original}\n\nYour previous reply was rejected: {error}\n"
        f"Previous reply (truncated): {reply[:400]}\n"
        "Return only the corrected JSON object."
    )


def _decode_first(text: str, openers: str, kinds: tuple[type, ...]) -> Any:
    """First JSON value starting at one of `openers` that decodes to one of `kinds`, else None."""
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in openers:
            continue
        try:
            value, _ = decoder.raw_decode(text, index)
        except ValueError:
            continue
        if isinstance(value, kinds):
            return value
    return None


def find_json(text: str, openers: str = "{", kinds: tuple[type, ...] = (dict,)) -> Any:
    """Find a JSON value in a model reply: a fenced block first, then the whole text.

    Prose around the value may contain braces; each candidate start position is
    tried in order with a real JSON decoder. Returns None when nothing decodes.
    """
    for candidate in [m.group(1) for m in _FENCE_RE.finditer(text)] + [text]:
        value = _decode_first(candidate, openers, kinds)
        if value is not None:
            return value
    return None


def extract_json_object(text: str) -> Any:
    """Parse the JSON object in a model reply.

    Prefers a markdown code fence, tolerates prose (with or without braces)
    before or after the object. Raises PlanValidationError when no object parses.
    """
    value = find_json(text)
    if value is None:
        raise PlanValidationError("reply does not contain a valid JSON object")
    return value


def _parse_brief(brief: Any, where: str, errors: list[str]) -> tuple[str, str, tuple[str, ...]]:
    """A workspace plan brief: an object with goal, context and done_criteria."""
    if not isinstance(brief, dict):
        errors.append(f"{where}: brief must be an object with goal, context and done_criteria")
        return "", "", ()
    unknown = sorted(set(brief) - set(BRIEF_FIELDS))
    if unknown:
        errors.append(f"{where}: unknown brief fields {unknown}")
    goal, context, done = brief.get("goal"), brief.get("context", ""), brief.get("done_criteria")
    if not isinstance(goal, str) or not goal.strip():
        errors.append(f"{where}: brief.goal must be a non-empty string")
        goal = ""
    if not isinstance(context, str):
        errors.append(f"{where}: brief.context must be a string")
        context = ""
    if (
        not isinstance(done, list)
        or not done
        or len(done) > MAX_DONE_CRITERIA
        or not all(isinstance(c, str) and c.strip() for c in done)
    ):
        errors.append(f"{where}: brief.done_criteria must be a list of 1 to {MAX_DONE_CRITERIA} non-empty strings")
        done = []
    return goal, context, tuple(" ".join(c.split()) for c in done)


def parse_assignment(
    text: str,
    selector: RouteSelector,
    max_subtasks: int,
    allowed_actions: Iterable[str] = ("generate",),
    workspace: bool = False,
) -> list[Subtask]:
    """Strictly validate the orchestrator's JSON plan and return it in dependency order.

    Actions are limited to `allowed_actions` (generate plus the actions declared
    in policy.yaml), so the model cannot invent an action the policy does not know.
    """
    allowed = set(allowed_actions) | {"generate"}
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
        context, done = "", ()
        mode = entry.get("mode", AGENT_MODE if workspace else CALL_MODE)
        if mode not in MODES or (mode == AGENT_MODE and not workspace):
            allowed_modes = MODES if workspace else (CALL_MODE,)
            errors.append(f"{where}: mode must be one of {list(allowed_modes)}")
            mode = CALL_MODE
        brief = entry.get("brief")
        if workspace:
            brief, context, done = _parse_brief(brief, where, errors)
        elif not isinstance(brief, str) or not brief.strip():
            errors.append(f"{where}: brief must be a non-empty string")
            brief = ""
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f"{where}: reason must be a non-empty string")
            reason = ""
        task_type, route = entry.get("task_type"), entry.get("route")
        if not isinstance(task_type, str) or not isinstance(route, str):
            errors.append(f"{where}: task_type and route must be strings")
        else:
            errors += [f"{where}: {e}" for e in selector.assignment_errors(task_type, route)]
        deps = entry.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            errors.append(f"{where}: depends_on must be a list of ids")
            deps = []
        action = entry.get("action", "generate")
        if not isinstance(action, str) or not _ACTION_RE.match(action):
            errors.append(f"{where}: action must be a lower case identifier")
            action = "generate"
        elif action not in allowed:
            errors.append(f"{where}: action {action!r} is not one of {sorted(allowed)}")
            action = "generate"
        max_tokens = entry.get("max_tokens", DEFAULT_SUBTASK_MAX_TOKENS)
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or not PLAN_MIN_MAX_TOKENS <= max_tokens <= PLAN_MAX_MAX_TOKENS
        ):
            errors.append(f"{where}: max_tokens must be an integer from {PLAN_MIN_MAX_TOKENS} to {PLAN_MAX_MAX_TOKENS}")
            max_tokens = DEFAULT_SUBTASK_MAX_TOKENS
        risk, security = entry.get("risk"), entry.get("security")
        if risk is not None and risk not in LEVELS:
            errors.append(f"{where}: risk must be one of {list(LEVELS)}")
            risk = None
        if security is not None and not isinstance(security, bool):
            errors.append(f"{where}: security must be true or false")
            security = None
        subtasks.append(
            Subtask(
                id=sid,
                prompt=brief,
                task_type=str(task_type),
                depends_on=tuple(deps),
                action=action,
                route=str(route),
                reason=" ".join(str(reason).split()),
                max_tokens=max_tokens,
                mode=mode if workspace else None,
                context=context,
                done_criteria=done,
                risk=risk,
                security=security,
            )
        )
    if errors:
        raise PlanValidationError("; ".join(errors))
    try:
        return order_subtasks(subtasks, selector.roster.task_types)
    except PlanValidationError:
        raise
    except JobError as exc:
        raise PlanValidationError(str(exc)) from exc


class AssignmentPlanner:
    """Ask the orchestrator model for an assignment plan through `complete(prompt) -> reply text`.

    The caller supplies `complete`, which is where budget accounting and audit
    logging happen.
    """

    def __init__(
        self,
        complete: Callable[[str], str],
        selector: RouteSelector,
        *,
        max_subtasks: int = 8,
        max_attempts: int = 2,
        on_rejected: Callable[[int, str, str], None] | None = None,
        allowed_actions: Iterable[str] = ("generate",),
        workspace_listing: str | None = None,
        ask_risk: bool = False,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.complete = complete
        self.selector = selector
        self.max_subtasks = max_subtasks
        self.max_attempts = max_attempts
        self.on_rejected = on_rejected
        self.allowed_actions = tuple(sorted(set(allowed_actions) | {"generate"}))
        self.workspace_listing = workspace_listing
        self.ask_risk = ask_risk
        self.notes = ""  # approved lessons for the orchestrator (lessons.render_for_planner)

    def plan(self, job: Job, revision_note: str = "") -> list[Subtask]:
        """Ask for a plan. `revision_note` (from the plan verifier) is appended to the request."""
        if not job.goal.strip():
            raise PlanningError("the orchestrator model needs a goal")
        original = (
            build_assignment_prompt(
                job,
                self.selector,
                self.max_subtasks,
                self.allowed_actions,
                self.workspace_listing,
                ask_risk=self.ask_risk,
            )
            + self.notes
            + revision_note
        )
        workspace = self.workspace_listing is not None
        prompt = original
        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            reply = self.complete(prompt)
            try:
                return parse_assignment(
                    reply, self.selector, self.max_subtasks, self.allowed_actions, workspace=workspace
                )
            except PlanValidationError as exc:
                last_error = str(exc)
                if self.on_rejected is not None:
                    self.on_rejected(attempt, last_error, reply)
                prompt = build_plan_retry_prompt(original, reply, last_error)
        raise PlanningError(f"orchestrator plan rejected after {self.max_attempts} attempts: {last_error}")
