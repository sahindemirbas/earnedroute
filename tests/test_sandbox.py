"""Optional bubblewrap sandbox for agent commands (policy `commands: {sandbox: bwrap}`)."""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from earnedroute.approval import (
    SANDBOX_BWRAP,
    ApprovalDecision,
    ApprovalGate,
    CommandPolicy,
    Policy,
    PolicyError,
    load_policy,
)
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator
from earnedroute.planner import Job, JobError, Subtask
from earnedroute.providers import MockProvider
from earnedroute.providers.base import ToolCall
from earnedroute.sandbox import SandboxError, bwrap_argv, check_sandbox, sandbox_usable, wrap_command
from earnedroute.tools import build_toolset

from .conftest import POLICY_YAML

PY = sys.executable
needs_bwrap = pytest.mark.skipif(not sys.platform.startswith("linux") or not sandbox_usable(),
                                 reason="bwrap is not installed or user namespaces are not available")


def run(tools, command):
    return tools.execute(ToolCall(id="c1", name="run_command", arguments={"command": command}))


def sandboxed(ws, network=False):
    gate = ApprovalGate(Policy(), lambda action: ApprovalDecision.approve())  # the policy is not under test here
    return build_toolset(ws, commands=CommandPolicy(sandbox=SANDBOX_BWRAP, sandbox_network=network), gate=gate)


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


def test_policy_keys_and_default_off():
    commands = load_policy(POLICY_YAML).commands
    assert commands.sandbox == "off" and commands.sandbox_network is False
    assert CommandPolicy.from_dict({"sandbox": "bwrap"}).sandbox == "bwrap"
    assert CommandPolicy.from_dict({"sandbox": False}).sandbox == "off"  # YAML reads a bare off as false
    with pytest.raises(PolicyError):
        CommandPolicy.from_dict({"sandbox": "docker"})
    with pytest.raises(PolicyError):
        CommandPolicy.from_dict({"sandbox": "bwrap", "sandbox_network": "yes"})


def test_off_leaves_commands_unchanged(tmp_path):
    assert wrap_command(["ls", "-l"], CommandPolicy(), tmp_path, tmp_path) == ["ls", "-l"]


def test_bwrap_command_line(tmp_path):
    argv = bwrap_argv("/usr/bin/bwrap", ["ls"], tmp_path, tmp_path)
    assert argv[:5] == ["/usr/bin/bwrap", "--ro-bind", "/", "/", "--dev"]
    for flag in ("--unshare-net", "--unshare-pid", "--die-with-parent"):
        assert flag in argv
    assert argv[-2:] == ["--", "ls"]
    assert "--unshare-net" not in bwrap_argv("/usr/bin/bwrap", ["ls"], tmp_path, tmp_path, network=True)


def test_missing_bwrap_fails_at_start(monkeypatch, tmp_path, two_family_roster):
    monkeypatch.setattr("earnedroute.sandbox.find_bwrap", lambda env=None: None)
    with pytest.raises(SandboxError, match="bwrap was not found"):
        check_sandbox(CommandPolicy(sandbox=SANDBOX_BWRAP))
    policy = load_policy(POLICY_YAML)
    policy = dataclasses.replace(policy, commands=CommandPolicy(sandbox=SANDBOX_BWRAP))
    orch = Orchestrator(two_family_roster, {"mock": MockProvider()}, memory=Memory(), policy=policy,
                        sleep=lambda s: None, runs_dir=tmp_path / "runs")
    job = Job(name="ws", goal="", subtasks=(Subtask(id="s", prompt="x", task_type="coding"),))
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(JobError, match="command sandbox: .*install bubblewrap"):
        orch.run(job, workspace=ws)
    assert not (tmp_path / "runs").exists()  # nothing ran, not even the working copy


def test_missing_bwrap_never_runs_unsandboxed(monkeypatch, ws):
    monkeypatch.setattr("earnedroute.sandbox.find_bwrap", lambda env=None: None)
    res = run(sandboxed(ws), f"{PY} -c \"open('made.txt', 'w').write('x')\"")
    assert not res.ok and "not run" in res.text and not (ws / "made.txt").exists()


@needs_bwrap
def test_sandboxed_command_can_write_inside_the_working_copy(ws):
    res = run(sandboxed(ws), f"{PY} -c \"open('inside.txt', 'w').write('ok')\"")
    assert res.ok and "exit code 0" in res.text, res.text
    assert (ws / "inside.txt").read_text() == "ok"


@needs_bwrap
def test_sandboxed_command_cannot_write_outside_the_working_copy(ws, tmp_path):
    outside = tmp_path / "outside.txt"
    res = run(sandboxed(ws), f"{PY} -c \"open('{outside}', 'w').write('escaped')\"")
    # The property is that nothing reaches the host. Under /tmp the command sees a throwaway tmpfs,
    # so the write can succeed there and is discarded; anywhere else it must fail outright.
    assert not outside.exists()
    if Path("/tmp") not in outside.resolve().parents:
        assert "exit code 0" not in res.text, res.text


@needs_bwrap
def test_sandboxed_command_has_no_network(ws):
    probe = ("import socket; s = socket.socket(); s.settimeout(3); "
             "s.connect(('192.0.2.1', 9)); print('connected')")
    res = run(sandboxed(ws), f"{PY} -c \"{probe}\"")
    assert "exit code 0" not in res.text and "\nconnected" not in res.text, res.text
    listing = run(sandboxed(ws), f"{PY} -c \"import socket; print(sorted(n for _, n in socket.if_nameindex()))\"")
    assert listing.ok and "['lo']" in listing.text, listing.text
