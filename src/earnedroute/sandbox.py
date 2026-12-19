"""Optional OS-level sandbox for agent commands: bubblewrap (bwrap), Linux only.

With `commands: {sandbox: bwrap}` in policy.yaml, every command that an agent
worker or the verifying reviewer runs is started as

    bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp
          --bind <command home> <command home> --bind <workspace> <workspace>
          --chdir <workspace> --unshare-pid --unshare-ipc --unshare-uts
          [--unshare-net] --die-with-parent --new-session -- <command>

so the command sees the system read-only, can write only in the working copy
(and its own throwaway home and /tmp, both discarded), has no network unless
`sandbox_network: true`, and lives in its own PID namespace that ends with it.

This is not a virtual machine: the command still talks to the host kernel, so
a kernel bug can still be used to break out, and it can read every file the
user running earnedroute can read. See docs/parallel-and-sandbox.md.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from .approval import SANDBOX_BWRAP, CommandPolicy

PROBE_TIMEOUT_S = 15.0
INSTALL_HINT = (
    "install bubblewrap (Debian and Ubuntu: apt install bubblewrap; Fedora: dnf install bubblewrap) "
    "or set commands.sandbox to off in policy.yaml"
)


class SandboxError(RuntimeError):
    """The sandbox the policy asks for cannot be used."""


def find_bwrap(env: Mapping[str, str] | None = None) -> str | None:
    path = (env or os.environ).get("PATH") or os.defpath
    return shutil.which("bwrap", path=path)


def bwrap_argv(
    bwrap: str, argv: Sequence[str], workspace: str | Path, home: str | Path, network: bool = False
) -> list[str]:
    """The bwrap command line that runs argv with the working copy as the only writable host folder."""
    ws, home_dir = str(Path(workspace).resolve()), str(Path(home).resolve())
    args = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--bind",
        home_dir,
        home_dir,
        "--bind",
        ws,
        ws,
        "--chdir",
        ws,
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
    ]
    if not network:
        args.append("--unshare-net")
    args += ["--die-with-parent", "--new-session", "--", *argv]
    return args


def wrap_command(
    argv: Sequence[str],
    policy: CommandPolicy,
    workspace: str | Path,
    home: str | Path,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """argv unchanged when the sandbox is off, else wrapped in bwrap. Raises SandboxError, never falls back."""
    if policy.sandbox != SANDBOX_BWRAP:
        return list(argv)
    bwrap = find_bwrap(env) or find_bwrap()
    if bwrap is None:
        raise SandboxError(f"policy asks for the bwrap sandbox but bwrap was not found; {INSTALL_HINT}")
    return bwrap_argv(bwrap, argv, workspace, home, policy.sandbox_network)


def check_sandbox(policy: CommandPolicy, scratch: str | Path | None = None) -> None:
    """Fail early with an actionable message if the configured sandbox cannot run a command."""
    if policy.sandbox != SANDBOX_BWRAP:
        return
    bwrap = find_bwrap()
    if bwrap is None:
        raise SandboxError(
            f"policy asks for the bwrap sandbox (commands.sandbox: bwrap) but bwrap was not "
            f"found on PATH; {INSTALL_HINT}"
        )
    import tempfile

    with tempfile.TemporaryDirectory(prefix="earnedroute-sandbox-probe-", dir=scratch) as tmp:
        argv = bwrap_argv(bwrap, ["true"], tmp, tmp, policy.sandbox_network)
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=PROBE_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(f"bwrap could not be started ({exc}); {INSTALL_HINT}") from exc
    if proc.returncode != 0:
        detail = " ".join(proc.stdout.decode("utf-8", errors="replace").split())[:300]
        raise SandboxError(
            f"bwrap is installed but cannot create a sandbox here ({detail or f'exit code {proc.returncode}'}). "
            "Unprivileged user namespaces may be disabled (check kernel.unprivileged_userns_clone or "
            f"user.max_user_namespaces, or an AppArmor rule for bwrap); otherwise {INSTALL_HINT}"
        )


def sandbox_usable() -> bool:
    """True if a bwrap sandbox can be created on this machine (used by the tests to skip)."""
    try:
        check_sandbox(CommandPolicy(sandbox=SANDBOX_BWRAP))
    except SandboxError:
        return False
    return True
