"""Workspace tools: path confinement, output caps, command policy, env scrubbing, timeouts."""

from __future__ import annotations

import os
import time

import pytest

from earnedroute.approval import ApprovalDecision, ApprovalGate, CommandPolicy, Policy, PolicyError, load_policy
from earnedroute.providers.base import ToolCall
from earnedroute.tools import (
    OUTPUT_CAP,
    READ_ONLY_TOOL_NAMES,
    Workspace,
    build_toolset,
    classify_command,
    diff_snapshots,
    has_shell_syntax,
    minimal_env,
    snapshot,
)

from .conftest import POLICY_YAML

PY = "python3"  # on the default allow list and on PATH in CI


def call(toolset, name, **args):
    return toolset.execute(ToolCall(id="c1", name=name, arguments=args))


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "a.txt").write_text("one\ntwo\nthree\n")
    (root / "pkg").mkdir()
    (root / "pkg" / "m.py").write_text("def f():\n    return 1\n")
    (tmp_path / "secret.txt").write_text("outside")
    return root


def test_paths_are_confined(ws, tmp_path):
    tools = build_toolset(ws)
    for path in ("../secret.txt", "pkg/../../secret.txt", str(tmp_path / "secret.txt"), "/etc/hostname"):
        res = call(tools, "read_file", path=path)
        assert not res.ok and "outside the workspace" in res.text
    res = call(tools, "write_file", path="../escape.txt", content="x")
    assert not res.ok and not (tmp_path / "escape.txt").exists()
    # an absolute path inside the workspace is fine
    assert call(tools, "read_file", path=str(ws / "a.txt")).ok


def test_symlink_escape_is_refused(ws, tmp_path):
    (ws / "link.txt").symlink_to(tmp_path / "secret.txt")
    (ws / "linkdir").symlink_to(tmp_path)
    tools = build_toolset(ws)
    assert "outside the workspace" in call(tools, "read_file", path="link.txt").text
    res = call(tools, "write_file", path="linkdir/new.txt", content="x")
    assert not res.ok and not (tmp_path / "new.txt").exists()
    assert "outside the workspace" in call(tools, "replace_in_file", path="link.txt", old_text="o",
                                           new_text="x").text
    assert (tmp_path / "secret.txt").read_text() == "outside"


def test_file_tools(ws):
    tools = build_toolset(ws)
    listing = call(tools, "list_dir")
    assert listing.ok and "pkg/" in listing.text and "a.txt" in listing.text
    read = call(tools, "read_file", path="a.txt", start_line=2, end_line=2)
    assert read.ok and read.text.endswith("two") and "lines 2-2 of 3" in read.text
    assert call(tools, "write_file", path="new/b.txt", content="hello").ok
    assert (ws / "new" / "b.txt").read_text() == "hello"
    assert call(tools, "replace_in_file", path="pkg/m.py", old_text="return 1", new_text="return 2").ok
    assert "return 2" in (ws / "pkg" / "m.py").read_text()
    missing = call(tools, "replace_in_file", path="a.txt", old_text="four", new_text="x")
    assert not missing.ok and "not found" in missing.text
    (ws / "dup.txt").write_text("x x")
    dup = call(tools, "replace_in_file", path="dup.txt", old_text="x", new_text="y")
    assert not dup.ok and "2 times" in dup.text
    found = call(tools, "search", pattern=r"def \w+", glob="*.py")
    assert found.ok and found.text == "pkg/m.py:1: def f():"
    assert "invalid regular expression" in call(tools, "search", pattern="(").text
    assert "missing required argument 'path'" in call(tools, "read_file").text
    assert "unknown tool" in call(tools, "delete_everything").text
    assert not call(tools, "write_file", path=".git/config", content="x").ok


def test_outputs_are_capped(ws):
    (ws / "big.txt").write_text("x" * (OUTPUT_CAP * 3))
    tools = build_toolset(ws)
    res = call(tools, "read_file", path="big.txt")
    assert res.ok and len(res.text) < OUTPUT_CAP + 200 and "output cut" in res.text
    out = call(tools, "run_command", command=f"{PY} -c \"print('y' * 50000)\"")
    assert out.ok and len(out.text) < OUTPUT_CAP + 200 and "output cut" in out.text


def test_command_policy_classification():
    policy = CommandPolicy()
    assert classify_command("python -m pytest -q", policy).kind == "allow"
    assert classify_command("git status --short", policy).kind == "allow"
    assert classify_command("git push origin main", policy).kind == "approve"
    assert classify_command("make build", policy).kind == "approve"
    assert classify_command("cat /etc/passwd", policy).kind == "approve"  # leaves the workspace
    assert classify_command("cat ../x", policy).kind == "approve"
    assert classify_command("sudo ls", policy).kind == "deny"
    assert classify_command("/usr/bin/sudo ls", policy).kind == "deny"
    for cmd in ("ls | wc", "ls; ls", "ls && ls", "ls > out", "echo $(id)", "echo `id`", "ls\nls"):
        assert has_shell_syntax(cmd)
        assert classify_command(cmd, policy).kind == "invalid"
    assert not has_shell_syntax("python -c 'print(1); print(2)'")
    assert classify_command("python -c 'print(1); print(2)'", policy).kind == "allow"
    assert classify_command("echo 'open", policy).kind == "invalid"
    shell = CommandPolicy(allow_shell=True)
    decision = classify_command("ls | wc -l", shell)
    assert decision.kind == "approve" and decision.shell and decision.argv[:2] == ("/bin/sh", "-c")
    assert classify_command("ls | sudo tee x", shell).kind == "deny"


def test_run_command_policy_and_gate(ws):
    asked = []

    def approver(action):
        asked.append(action)
        return ApprovalDecision.reject("not today")

    gate = ApprovalGate(Policy(), approver)  # run_command is needs_approval by default
    tools = build_toolset(ws, gate=gate)
    ok = call(tools, "run_command", command=f"{PY} -c \"print('hi')\"")
    assert ok.ok and "exit code 0" in ok.text and "hi" in ok.text and not asked
    refused = call(tools, "run_command", command="touch made.txt")
    assert not refused.ok and "rejected" in refused.text and not (ws / "made.txt").exists()
    assert asked[0].action_type == "run_command" and asked[0].payload == {"command": "touch made.txt"}
    assert "deny list" in call(tools, "run_command", command="sudo ls").text
    assert "shell syntax" in call(tools, "run_command", command="ls | wc").text
    approved = build_toolset(ws, gate=ApprovalGate(Policy(), lambda a: ApprovalDecision.approve()))
    assert call(approved, "run_command", command="touch made.txt").ok and (ws / "made.txt").exists()
    assert "no approval" in call(build_toolset(ws), "run_command", command="touch y").text
    failing = call(tools, "run_command", command=f"{PY} -c \"import sys; sys.exit(3)\"")
    assert failing.ok and "exit code 3" in failing.text
    assert "command not found" in call(approved, "run_command", command="no-such-binary-xyz").text
    # a permissive default does not make unlisted commands run unasked; an explicit entry does
    lax = build_toolset(ws, gate=ApprovalGate(Policy(default="auto"), approver))
    assert not call(lax, "run_command", command="touch lax.txt").ok and not (ws / "lax.txt").exists()
    banned = build_toolset(ws, gate=ApprovalGate(Policy(actions={"run_command": "forbidden"}), approver))
    assert "forbidden" in call(banned, "run_command", command="touch b.txt").text


def test_read_only_toolset(ws):
    tools = build_toolset(ws, read_only=True, gate=ApprovalGate(Policy(), lambda a: ApprovalDecision.approve()))
    assert tools.names == READ_ONLY_TOOL_NAMES
    assert "unknown tool" in call(tools, "write_file", path="x", content="y").text
    res = call(tools, "run_command", command="touch x")
    assert not res.ok and "read-only" in res.text and not (ws / "x").exists()
    assert call(tools, "run_command", command="ls").ok


def test_env_is_scrubbed(ws, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-fake-parent-key")
    monkeypatch.setenv("SOME_TOKEN", "tok-fake")
    monkeypatch.setenv("HARMLESS_SETTING", "visible")
    commands = CommandPolicy(env_allow=("HARMLESS_SETTING", "SOME_TOKEN"))
    tools = build_toolset(ws, commands=commands)
    res = call(tools, "run_command", command=f"{PY} -c \"import os; print(sorted(os.environ.items()))\"")
    assert res.ok
    assert "sk-fake-parent-key" not in res.text and "tok-fake" not in res.text
    assert "ANTHROPIC_API_KEY" not in res.text and "visible" in res.text
    env = minimal_env("/tmp/h", ["GITHUB_TOKEN", "X_SECRET", "PATH"], {"GITHUB_TOKEN": "t", "PATH": "/bin"})
    assert "GITHUB_TOKEN" not in env and env["HOME"] == "/tmp/h" and env["PATH"] == "/bin"


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups are POSIX only")
def test_timeout_kills_the_process_group(ws):
    # The child starts a grandchild that would write a file after 3 s; killing the group stops both.
    script = ("import subprocess, sys, time; "
              "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3); open(\\'late.txt\\', \\'w\\')']); "
              "time.sleep(30)")
    tools = build_toolset(ws, commands=CommandPolicy(timeout_s=0.5))
    start = time.monotonic()
    res = call(tools, "run_command", command=f"{PY} -c \"{script}\"")
    assert res.ok and "timed out after 0.5 s" in res.text
    assert time.monotonic() - start < 10
    time.sleep(3.5)
    assert not (ws / "late.txt").exists()


def test_snapshot_diff(ws):
    before = snapshot(ws)
    (ws / "a.txt").write_text("changed")
    (ws / "pkg" / "m.py").unlink()
    (ws / "c.txt").write_text("new")
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("ignored")
    changes = diff_snapshots(before, snapshot(ws))
    assert changes.to_dict() == {"added": ["c.txt"], "modified": ["a.txt"], "deleted": ["pkg/m.py"]}
    assert not diff_snapshots(before, before)


def test_policy_yaml_command_and_agent_sections():
    policy = load_policy(POLICY_YAML)
    assert policy.commands.allow[:2] == ("python", "python3") and "git diff" in policy.commands.allow
    assert "sudo" in policy.commands.deny and policy.commands.allow_shell is False
    assert "run_command" not in policy.actions  # not offered to the planner as a subtask action
    assert (policy.agent.max_steps, policy.commands.timeout_s) == (20, 60.0)
    assert Policy.from_dict({}).commands == CommandPolicy()
    for bad in ({"commands": {"allow": "python"}}, {"commands": {"allow_shell": "yes"}},
                {"agent": {"max_steps": 0}}, {"commands": {"timeout_s": -1}}):
        with pytest.raises(PolicyError):
            Policy.from_dict(bad)
    assert isinstance(Workspace(POLICY_YAML.parent).root, type(POLICY_YAML))
