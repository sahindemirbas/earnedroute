"""Workspace tools for agent workers.

An agent worker gets a workspace folder and a tool set: list_dir, read_file,
write_file, replace_in_file, search and run_command. Every path is confined to
the workspace root (absolute paths outside it, `..` escapes and symlinks that
resolve outside are refused). Every tool returns short text; a failure is
returned as text starting with "error:" so the model can act on it, never
raised into the agent loop. Every output is capped.

run_command is NOT a sandbox. It runs without a shell, in the workspace
folder, in its own process group that is killed on timeout, with a minimal
environment that holds no provider keys. But an allowed command such as python
can still read and write anything the user running earnedroute can. Use a
container or a throwaway machine for untrusted work.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .approval import AUTO, FORBIDDEN, NEEDS_APPROVAL, ApprovalGate, CommandPolicy, GateResult, ProposedAction
from .providers.base import ToolCall, ToolSpec
from .sandbox import SandboxError, wrap_command

OUTPUT_CAP = 8000  # characters per tool result
READ_FILE_MAX_BYTES = 2_000_000  # read_file refuses bigger files
SEARCH_MAX_FILE_BYTES = 1_000_000  # search skips bigger files
SEARCH_MAX_RESULTS = 100
LIST_MAX_ENTRIES = 500
SKIP_DIRS = frozenset({".git"})
# Environment variable names that are never passed to a command, even when allowlisted.
SECRET_ENV_PATTERN = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|SESSION", re.IGNORECASE)
SHELL_OPERATOR_CHARS = frozenset(";|&<>()\n`")
RUN_COMMAND_ACTION = "run_command"

TOOL_NAMES = ("list_dir", "read_file", "write_file", "replace_in_file", "search", "run_command")
READ_ONLY_TOOL_NAMES = ("list_dir", "read_file", "search", "run_command")


class ToolError(Exception):
    """A tool could not do what was asked. The message is shown to the model."""


def cap_text(text: str, limit: int = OUTPUT_CAP) -> str:
    """Cut text to `limit` characters and say so."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[output cut: showing {limit} of {len(text)} characters]"


# ---------------------------------------------------------------- workspace


class Workspace:
    """A folder the agent may work in. All tool paths are resolved against its root."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError(f"workspace '{root}' is not a folder")

    def resolve(self, path: Any) -> Path:
        """Resolve a tool path (following symlinks) and refuse anything outside the root."""
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path must be a non-empty string")
        candidate = Path(path.strip())
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()  # follows symlinks, so a link pointing outside is caught
        if resolved != self.root and self.root not in resolved.parents:
            raise ToolError(f"path '{path}' is outside the workspace; use a path relative to the workspace root")
        return resolved

    def rel(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix() or "."


def snapshot(root: str | Path) -> dict[str, str]:
    """Relative path to content hash for every file under root (the .git folder is skipped)."""
    base = Path(root).resolve()
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(base).as_posix()
            if path.is_symlink():
                out[rel] = "symlink:" + os.readlink(path)
                continue
            try:
                out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                out[rel] = "unreadable"
    return out


@dataclass(frozen=True)
class FileChanges:
    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()

    @property
    def all(self) -> tuple[str, ...]:
        return tuple(sorted(self.added + self.modified + self.deleted))

    def __bool__(self) -> bool:
        return bool(self.added or self.modified or self.deleted)

    def to_dict(self) -> dict[str, list[str]]:
        return {"added": list(self.added), "modified": list(self.modified), "deleted": list(self.deleted)}


def diff_snapshots(before: Mapping[str, str], after: Mapping[str, str]) -> FileChanges:
    return FileChanges(
        added=tuple(sorted(set(after) - set(before))),
        modified=tuple(sorted(k for k in set(before) & set(after) if before[k] != after[k])),
        deleted=tuple(sorted(set(before) - set(after))),
    )


# ---------------------------------------------------------------- commands


@dataclass(frozen=True)
class CommandDecision:
    kind: str  # allow, approve, deny, invalid
    argv: tuple[str, ...] = ()
    reason: str = ""
    shell: bool = False


def has_shell_syntax(command: str) -> bool:
    """True if the command uses shell operators outside quotes (pipes, ;, &, redirects, $(...), backticks)."""
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(command):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
            elif quote == '"' and (ch == "`" or command.startswith("$(", i)):
                return True
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in SHELL_OPERATOR_CHARS or command.startswith("$(", i):
            return True
    return False


def _prefix_match(argv: list[str], entry: str) -> bool:
    words = shlex.split(entry)
    return bool(words) and argv[: len(words)] == words


def _leaves_workspace(arg: str) -> bool:
    """Heuristic: an argument that looks like a path outside the workspace."""
    value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
    return value.startswith(("/", "~")) or ".." in Path(value).parts


def classify_command(command: str, policy: CommandPolicy) -> CommandDecision:
    """Decide whether a command runs freely, needs approval, is refused or is malformed."""
    if not isinstance(command, str) or not command.strip():
        return CommandDecision("invalid", reason="command must be a non-empty string")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return CommandDecision("invalid", reason=f"could not parse the command ({exc}); check the quotes")
    if not argv:
        return CommandDecision("invalid", reason="command is empty")
    words = [os.path.basename(w) for w in argv]
    for entry in policy.deny:
        single = len(shlex.split(entry)) == 1
        if _prefix_match(argv, entry) or (single and entry in (words if has_shell_syntax(command) else words[:1])):
            return CommandDecision("deny", tuple(argv), f"'{entry}' is on the deny list and is never run")
    if has_shell_syntax(command):
        if not policy.allow_shell:
            return CommandDecision(
                "invalid",
                reason="shell syntax (pipes, ;, &, redirects, $(...), backticks, newlines) is not allowed: commands "
                "run without a shell. Run one command per run_command call, and use write_file to create files.",
            )
        return CommandDecision("approve", ("/bin/sh", "-c", command), "shell command", shell=True)
    if any(_prefix_match(argv, entry) for entry in policy.allow):
        if any(_leaves_workspace(a) for a in argv[1:]):
            return CommandDecision("approve", tuple(argv), "an argument points outside the workspace")
        return CommandDecision("allow", tuple(argv), "on the allow list")
    return CommandDecision("approve", tuple(argv), "not on the allow list")


def minimal_env(home: str, env_allow: Iterable[str] = (), parent: Mapping[str, str] | None = None) -> dict[str, str]:
    """A small environment for commands: PATH, HOME, TMPDIR, LANG and allowlisted names that are not secrets."""
    parent = os.environ if parent is None else parent
    env = {
        "PATH": parent.get("PATH") or os.defpath,
        "HOME": home,
        "TMPDIR": home,
        "LANG": parent.get("LANG") or "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",  # keep __pycache__ out of the workspace diff
        "PYTHONIOENCODING": "utf-8",
    }
    for name in env_allow:
        if SECRET_ENV_PATTERN.search(name):
            continue  # never pass a key, token or password, even if listed
        if name in parent:
            env[name] = parent[name]
    return env


@dataclass(frozen=True)
class CommandRun:
    exit_code: int | None
    output: str
    timed_out: bool
    duration_s: float


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - not POSIX
            proc.kill()
    except (ProcessLookupError, PermissionError):
        pass


def execute_command(
    argv: list[str] | tuple[str, ...], cwd: str | Path, timeout_s: float, env: Mapping[str, str]
) -> CommandRun:
    """Run argv in its own process group; on timeout kill the whole group."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        raise ToolError(f"command not found: {argv[0]}") from exc
    except OSError as exc:
        raise ToolError(f"could not start {argv[0]}: {exc}") from exc
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc)
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out = b""
    return CommandRun(
        None if timed_out else proc.returncode,
        (out or b"").decode("utf-8", errors="replace"),
        timed_out,
        time.monotonic() - start,
    )


# ---------------------------------------------------------------- tool set


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    text: str


@dataclass(frozen=True)
class Tool:
    spec: ToolSpec
    handler: Callable[[dict[str, Any]], str]
    read_only: bool


class ToolSet:
    """Named tools with their specs. execute() never raises."""

    def __init__(self, tools: Iterable[Tool], workspace: Workspace | None = None) -> None:
        self.tools = {t.spec.name: t for t in tools}
        self.workspace = workspace

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.tools)

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(t.spec for t in self.tools.values())

    def execute(self, call: ToolCall) -> ToolResult:
        if call.error:
            return ToolResult(call.name, False, cap_text(f"error: {call.error}"))
        tool = self.tools.get(call.name)
        if tool is None:
            return ToolResult(
                call.name, False, f"error: unknown tool '{call.name}'. Available tools: {', '.join(self.tools)}"
            )
        if not isinstance(call.arguments, dict):
            return ToolResult(call.name, False, "error: tool arguments must be a JSON object")
        try:
            text = tool.handler(dict(call.arguments))
        except ToolError as exc:
            return ToolResult(call.name, False, cap_text(f"error: {exc}"))
        except Exception as exc:  # a tool bug must not end the agent loop
            return ToolResult(call.name, False, cap_text(f"error: {exc.__class__.__name__}: {exc}"))
        return ToolResult(call.name, True, cap_text(text))


def _str_arg(args: dict[str, Any], key: str, default: str | None = None) -> str:
    value = args.get(key, default)
    if value is None:
        raise ToolError(f"missing required argument '{key}'")
    if not isinstance(value, str):
        raise ToolError(f"argument '{key}' must be a string")
    return value


def _int_arg(args: dict[str, Any], key: str) -> int | None:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise ToolError(f"argument '{key}' must be an integer")
    return int(value)


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


_PATH = {"type": "string", "description": "Path relative to the workspace root."}

TOOL_SPECS: dict[str, ToolSpec] = {
    "list_dir": ToolSpec(
        "list_dir",
        "List the files and folders in a workspace folder.",
        _schema({"path": {"type": "string", "description": "Folder, default '.'"}}, []),
    ),
    "read_file": ToolSpec(
        "read_file",
        f"Read a text file. Output is capped at {OUTPUT_CAP} characters; use a line range for long files.",
        _schema(
            {
                "path": _PATH,
                "start_line": {"type": "integer", "description": "First line, 1-based (optional)."},
                "end_line": {"type": "integer", "description": "Last line, inclusive (optional)."},
            },
            ["path"],
        ),
    ),
    "write_file": ToolSpec(
        "write_file",
        "Create or overwrite a text file with the given content.",
        _schema({"path": _PATH, "content": {"type": "string"}}, ["path", "content"]),
    ),
    "replace_in_file": ToolSpec(
        "replace_in_file",
        "Replace one exact piece of text in a file. old_text must occur exactly once; "
        "include context to make it unique.",
        _schema(
            {"path": _PATH, "old_text": {"type": "string"}, "new_text": {"type": "string"}},
            ["path", "old_text", "new_text"],
        ),
    ),
    "search": ToolSpec(
        "search",
        f"Search files for a regular expression. Returns path:line: text, at most {SEARCH_MAX_RESULTS} matches.",
        _schema(
            {
                "pattern": {"type": "string", "description": "Python regular expression."},
                "path": {"type": "string", "description": "Folder or file to search, default '.'"},
                "glob": {"type": "string", "description": "Only files whose name matches, e.g. *.py (optional)."},
            },
            ["pattern"],
        ),
    ),
    "run_command": ToolSpec(
        "run_command",
        "Run one command in the workspace root, without a shell (no pipes, ;, && or redirects). Returns the exit "
        "code and the combined output. Some commands need human approval or are refused.",
        _schema(
            {
                "command": {"type": "string", "description": "For example: python -m pytest -q"},
                "timeout_s": {"type": "number", "description": "Optional, cannot exceed the policy timeout."},
            },
            ["command"],
        ),
    ),
}


@dataclass
class WorkspaceTools:
    """Builds the tool handlers for one workspace. Use build_toolset() for the common case."""

    workspace: Workspace
    commands: CommandPolicy = field(default_factory=CommandPolicy)
    gate: ApprovalGate | None = None
    subtask_id: str = "agent"
    read_only: bool = False
    parent_env: Mapping[str, str] | None = None

    # -- file tools
    def list_dir(self, args: dict[str, Any]) -> str:
        folder = self.workspace.resolve(_str_arg(args, "path", "."))
        if not folder.is_dir():
            raise ToolError(f"'{_str_arg(args, 'path', '.')}' is not a folder")
        entries = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name))
        lines = []
        for entry in entries[:LIST_MAX_ENTRIES]:
            if entry.is_symlink():
                lines.append(f"{entry.name}@")
            elif entry.is_dir():
                lines.append(f"{entry.name}/")
            else:
                lines.append(f"{entry.name}  ({entry.stat().st_size} bytes)")
        if len(entries) > LIST_MAX_ENTRIES:
            lines.append(f"[{len(entries) - LIST_MAX_ENTRIES} more entries not shown]")
        return f"{self.workspace.rel(folder)}: {len(entries)} entries\n" + "\n".join(lines)

    def read_file(self, args: dict[str, Any]) -> str:
        path = self.workspace.resolve(_str_arg(args, "path"))
        if not path.is_file():
            raise ToolError(f"file '{args['path']}' does not exist")
        size = path.stat().st_size
        if size > READ_FILE_MAX_BYTES:
            raise ToolError(f"file is {size} bytes, above the {READ_FILE_MAX_BYTES} byte limit; use search instead")
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            raise ToolError("file looks binary; read_file only reads text")
        lines = data.decode("utf-8", errors="replace").splitlines()
        start, end = _int_arg(args, "start_line"), _int_arg(args, "end_line")
        first = max(1, start or 1)
        last = min(len(lines), end if end is not None else len(lines))
        if lines and first > len(lines):
            raise ToolError(f"start_line {first} is past the end of the file ({len(lines)} lines)")
        body = "\n".join(lines[first - 1 : last])
        header = f"{self.workspace.rel(path)}: lines {first}-{last} of {len(lines)}\n"
        if len(header) + len(body) > OUTPUT_CAP:
            body = body[: OUTPUT_CAP - len(header)] + (
                f"\n[output cut at {OUTPUT_CAP} characters; read a smaller line range with start_line and end_line]"
            )
        return header + body

    def _check_writable(self, path: Path) -> None:
        if SKIP_DIRS & set(path.relative_to(self.workspace.root).parts):
            raise ToolError("writing inside the .git folder is not allowed")
        if path.is_dir():
            raise ToolError(f"'{self.workspace.rel(path)}' is a folder")

    def write_file(self, args: dict[str, Any]) -> str:
        path = self.workspace.resolve(_str_arg(args, "path"))
        content = _str_arg(args, "content")
        self._check_writable(path)
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"{'overwrote' if existed else 'created'} {self.workspace.rel(path)} ({len(content)} characters)"

    def replace_in_file(self, args: dict[str, Any]) -> str:
        path = self.workspace.resolve(_str_arg(args, "path"))
        old, new = _str_arg(args, "old_text"), _str_arg(args, "new_text")
        self._check_writable(path)
        if not path.is_file():
            raise ToolError(f"file '{args['path']}' does not exist")
        if not old:
            raise ToolError("old_text must not be empty")
        text = path.read_text(encoding="utf-8", errors="replace")
        count = text.count(old)
        if count == 0:
            raise ToolError("old_text was not found in the file; read the file and copy the text exactly")
        if count > 1:
            raise ToolError(f"old_text occurs {count} times; include more surrounding text so it is unique")
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        return f"replaced 1 occurrence in {self.workspace.rel(path)}"

    def search(self, args: dict[str, Any]) -> str:
        try:
            regex = re.compile(_str_arg(args, "pattern"))
        except re.error as exc:
            raise ToolError(f"invalid regular expression: {exc}") from exc
        base = self.workspace.resolve(_str_arg(args, "path", "."))
        pattern = args.get("glob")
        if pattern is not None and not isinstance(pattern, str):
            raise ToolError("argument 'glob' must be a string")
        files = [base] if base.is_file() else []
        if base.is_dir():
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                files.extend(Path(dirpath) / f for f in sorted(filenames))
        results: list[str] = []
        for path in files:
            if pattern and not fnmatch.fnmatch(path.name, pattern):
                continue
            try:
                if path.is_symlink() or path.stat().st_size > SEARCH_MAX_FILE_BYTES:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8192]:
                continue
            for number, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                if regex.search(line):
                    results.append(f"{self.workspace.rel(path)}:{number}: {line.strip()[:200]}")
                    if len(results) >= SEARCH_MAX_RESULTS:
                        results.append(f"[stopped after {SEARCH_MAX_RESULTS} matches; narrow the pattern or path]")
                        return "\n".join(results)
        return "\n".join(results) if results else "no matches"

    # -- commands
    def run_command(self, args: dict[str, Any]) -> str:
        command = _str_arg(args, "command")
        timeout = self.commands.timeout_s
        if args.get("timeout_s") is not None:
            requested = args["timeout_s"]
            if isinstance(requested, bool) or not isinstance(requested, (int, float)) or requested <= 0:
                raise ToolError("argument 'timeout_s' must be a positive number")
            timeout = min(float(requested), timeout)
        decision = classify_command(command, self.commands)
        if decision.kind in ("invalid", "deny"):
            raise ToolError(f"command refused: {decision.reason}")
        status = "allowed by policy"
        if decision.kind == "approve":
            if self.read_only:
                raise ToolError(
                    f"command refused: {decision.reason}; this read-only tool set only runs "
                    f"commands on the allow list ({', '.join(self.commands.allow)})"
                )
            if self.gate is None:
                raise ToolError(f"command refused: {decision.reason} and no approval is available")
            gate = self._review(command, decision.reason)
            if not gate.allowed:
                raise ToolError(f"command not run: {gate.status}{': ' + gate.note if gate.note else ''}")
            status = f"{gate.status} by the approval gate"
            edited = gate.payload.get("command", command)
            if edited != command:
                command = str(edited)
                decision = classify_command(command, self.commands)
                if decision.kind in ("invalid", "deny"):
                    raise ToolError(f"edited command refused: {decision.reason}")
        home = tempfile.mkdtemp(prefix="earnedroute-cmd-")
        try:
            env = minimal_env(home, self.commands.env_allow, self.parent_env)
            try:
                argv = wrap_command(decision.argv, self.commands, self.workspace.root, home, env)
            except SandboxError as exc:  # never fall back to running unsandboxed
                raise ToolError(f"command not run: {exc}") from exc
            run = execute_command(argv, self.workspace.root, timeout, env)
        finally:
            shutil.rmtree(home, ignore_errors=True)
        head = (
            f"timed out after {timeout:g} s; the process group was killed"
            if run.timed_out
            else f"exit code {run.exit_code}"
        )
        return cap_text(f"$ {command}\n{head} ({status})\n{run.output}")

    def _review(self, command: str, reason: str) -> GateResult:
        """Ask the gate. run_command needs approval unless policy.yaml lists it under actions
        explicitly (auto or forbidden); the policy default does not apply here, so a permissive
        default never lets unlisted commands run unasked."""
        assert self.gate is not None
        mode = self.gate.policy.actions.get(RUN_COMMAND_ACTION, NEEDS_APPROVAL)
        action = ProposedAction(
            RUN_COMMAND_ACTION,
            self.subtask_id,
            {"command": command},
            description=f"agent wants to run a command ({reason})",
        )
        if mode in (AUTO, FORBIDDEN):
            return self.gate.review(action)
        strict = replace(self.gate.policy, actions={RUN_COMMAND_ACTION: NEEDS_APPROVAL})
        return ApprovalGate(strict, self.gate.callback).review(action)

    def tools(self) -> list[Tool]:
        names = READ_ONLY_TOOL_NAMES if self.read_only else TOOL_NAMES
        return [Tool(TOOL_SPECS[n], getattr(self, n), n in READ_ONLY_TOOL_NAMES) for n in names]


def build_toolset(
    workspace: str | Path | Workspace,
    *,
    commands: CommandPolicy | None = None,
    gate: ApprovalGate | None = None,
    subtask_id: str = "agent",
    read_only: bool = False,
    parent_env: Mapping[str, str] | None = None,
) -> ToolSet:
    """The tool set for one agent. read_only=True gives list_dir, read_file, search and run_command,
    where run_command only runs allow-listed commands (meant for a reviewer). An allowed command can
    still write files: read_only limits the tools, it does not sandbox commands."""
    ws = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    builder = WorkspaceTools(ws, commands or CommandPolicy(), gate, subtask_id, read_only, parent_env)
    return ToolSet(builder.tools(), ws)
