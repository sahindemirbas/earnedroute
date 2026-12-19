"""Action policy and the human approval gate.

policy.yaml maps action types to one of: auto, needs_approval, forbidden.
It can also pin a task type to a route (`pins`), which wins over the ledger
and the roster defaults.
Approval is an injectable callback that receives a ProposedAction and returns
an ApprovalDecision (approve, reject, or edit with a replacement payload).
The default callback denies, so nothing risky runs unattended by accident.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .lessons import LessonsPolicy, LessonsPolicyError
from .roles import RolesPolicy, RolesPolicyError

AUTO = "auto"
NEEDS_APPROVAL = "needs_approval"
FORBIDDEN = "forbidden"
MODES = (AUTO, NEEDS_APPROVAL, FORBIDDEN)
DEFAULT_MAX_OUTPUT_TOKENS = 4000  # cap for the retry of a reply cut off at max_tokens
DEFAULT_REVIEW_MAX_TOKENS = 1500  # output limit of the cross-family review call
# Commands an agent worker may run without asking. A prefix matches whole words:
# "git status" allows "git status --short" but not "git push".
DEFAULT_ALLOWED_COMMANDS = ("python", "python3", "pytest", "ruff", "ls", "cat", "git status", "git diff")
# Commands that are always refused, even with approval.
DEFAULT_DENIED_COMMANDS = ("sudo", "su", "doas", "dd", "mkfs", "shutdown", "reboot", "poweroff", "halt")
DEFAULT_COMMAND_TIMEOUT_S = 60.0
DEFAULT_AGENT_MAX_STEPS = 20
DEFAULT_AGENT_CONTEXT_CHARS = 60_000
DEFAULT_AGENT_MAX_TOKENS = 2048
SANDBOX_OFF = "off"
SANDBOX_BWRAP = "bwrap"
SANDBOX_MODES = (SANDBOX_OFF, SANDBOX_BWRAP)
# One approval prompt at a time, also when subtasks run on several workers (docs/parallel-and-sandbox.md).
_PROMPT_LOCK = threading.RLock()


class PolicyError(ValueError):
    """policy.yaml is malformed."""


@dataclass(frozen=True)
class ProposedAction:
    action_type: str
    subtask_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    inputs: dict[str, str] = field(default_factory=dict)  # outputs of earlier steps, for context


@dataclass(frozen=True)
class ApprovalDecision:
    verdict: str  # approve, reject, edit
    payload: dict[str, Any] | None = None
    note: str = ""

    @classmethod
    def approve(cls, note: str = "") -> ApprovalDecision:
        return cls("approve", None, note)

    @classmethod
    def reject(cls, note: str = "") -> ApprovalDecision:
        return cls("reject", None, note)

    @classmethod
    def edit(cls, payload: dict[str, Any], note: str = "") -> ApprovalDecision:
        return cls("edit", payload, note)


ApprovalCallback = Callable[[ProposedAction], ApprovalDecision]


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    status: str  # auto, approved, edited, rejected, forbidden
    payload: dict[str, Any]
    note: str = ""


def _str_list(data: dict, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = data.get(key, list(default))
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise PolicyError(f"'{key}' must be a list of non-empty strings")
    return tuple(v.strip() for v in value)


def _positive(data: dict, key: str, default: float, kind: type = int) -> Any:
    value = data.get(key, default)
    ok_types = (int, float) if kind is float else (int,)
    if isinstance(value, bool) or not isinstance(value, ok_types) or value <= 0:
        raise PolicyError(f"'{key}' must be a positive {'number' if kind is float else 'integer'}")
    return kind(value)


def _flag(data: dict, key: str, default: bool = False) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise PolicyError(f"'{key}' must be true or false")
    return value


@dataclass(frozen=True)
class CommandPolicy:
    """Rules for the run_command tool of agent workers. This is not a sandbox."""

    allow: tuple[str, ...] = DEFAULT_ALLOWED_COMMANDS  # run without asking
    deny: tuple[str, ...] = DEFAULT_DENIED_COMMANDS  # always refused
    allow_shell: bool = False  # if true, shell syntax is allowed but always needs approval
    timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S
    env_allow: tuple[str, ...] = ()  # extra environment variables passed to commands (never secrets)
    sandbox: str = SANDBOX_OFF  # off, or bwrap: run commands in a bubblewrap sandbox (sandbox.py)
    sandbox_network: bool = False  # with the bwrap sandbox: keep the network (default: no network)

    @classmethod
    def from_dict(cls, data: Any) -> CommandPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise PolicyError("'commands' must be a mapping")
        shell = data.get("allow_shell", False)
        if not isinstance(shell, bool):
            raise PolicyError("'commands.allow_shell' must be true or false")
        sandbox = data.get("sandbox", SANDBOX_OFF)
        if sandbox is False or sandbox is None:  # YAML reads a bare `off` as false
            sandbox = SANDBOX_OFF
        if sandbox not in SANDBOX_MODES:
            raise PolicyError(f"'commands.sandbox' must be one of {SANDBOX_MODES}")
        network = data.get("sandbox_network", False)
        if not isinstance(network, bool):
            raise PolicyError("'commands.sandbox_network' must be true or false")
        return cls(
            allow=_str_list(data, "allow", DEFAULT_ALLOWED_COMMANDS),
            deny=_str_list(data, "deny", DEFAULT_DENIED_COMMANDS),
            allow_shell=shell,
            timeout_s=_positive(data, "timeout_s", DEFAULT_COMMAND_TIMEOUT_S, float),
            env_allow=_str_list(data, "env_allow", ()),
            sandbox=sandbox,
            sandbox_network=network,
        )


@dataclass(frozen=True)
class AgentPolicy:
    """Limits for one agent worker."""

    max_steps: int = DEFAULT_AGENT_MAX_STEPS  # model calls per agent, not counting the truncation retry
    context_chars: int = DEFAULT_AGENT_CONTEXT_CHARS  # above this, older tool results are shortened
    max_tokens: int = DEFAULT_AGENT_MAX_TOKENS  # output limit of each agent model call
    escalate_on_truncation: bool = False  # a worker reply cut off at the limit moves to the next route, ungraded

    @classmethod
    def from_dict(cls, data: Any) -> AgentPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise PolicyError("'agent' must be a mapping")
        return cls(
            max_steps=_positive(data, "max_steps", DEFAULT_AGENT_MAX_STEPS),
            context_chars=_positive(data, "context_chars", DEFAULT_AGENT_CONTEXT_CHARS),
            max_tokens=_positive(data, "max_tokens", DEFAULT_AGENT_MAX_TOKENS),
            escalate_on_truncation=_flag(data, "escalate_on_truncation"),
        )


@dataclass(frozen=True)
class ParallelPolicy:
    """How many subtasks may run at the same time (docs/parallel-and-sandbox.md). 1 = one after another."""

    max_workers: int = 1

    @classmethod
    def from_dict(cls, data: Any) -> ParallelPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise PolicyError("'parallel' must be a mapping")
        return cls(max_workers=_positive(data, "max_workers", 1))


DEFAULT_MIN_SAMPLES = 8
DEFAULT_MIN_SUCCESS_BOUND = 0.7


@dataclass(frozen=True)
class RoutingPolicy:
    """Learned routing and probes (docs/learned-routing.md). Everything is off by default."""

    learned: bool = False  # choose routes per difficulty bucket from recorded outcomes
    min_samples: int = DEFAULT_MIN_SAMPLES  # outcomes needed in a bucket before they count
    min_success_bound: float = DEFAULT_MIN_SUCCESS_BOUND  # Wilson lower bound a route must reach
    probe_every: int = 0  # every Nth eligible subtask goes to a demoted route as a probe; 0 = off

    @classmethod
    def from_dict(cls, data: Any) -> RoutingPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise PolicyError("'routing' must be a mapping")
        learned = data.get("learned", False)
        if not isinstance(learned, bool):
            raise PolicyError("'routing.learned' must be true or false")
        probe = data.get("probe_every", 0)
        if isinstance(probe, bool) or not isinstance(probe, int) or probe < 0:
            raise PolicyError("'routing.probe_every' must be 0 (off) or a positive integer")
        bound = data.get("min_success_bound", DEFAULT_MIN_SUCCESS_BOUND)
        if isinstance(bound, bool) or not isinstance(bound, (int, float)) or not 0 < bound < 1:
            raise PolicyError("'routing.min_success_bound' must be a number between 0 and 1")
        return cls(
            learned=learned,
            min_samples=_positive(data, "min_samples", DEFAULT_MIN_SAMPLES),
            min_success_bound=float(bound),
            probe_every=probe,
        )


@dataclass(frozen=True)
class ReviewPolicy:
    """Rules for the reviewer agent's verdict (docs/receipts-and-resume.md).

    require_receipt: an agent-mode pass counts only with a valid passing check receipt on the reviewed
    tree; a pass without one is asked once more, then recorded as unreviewed. Off when built in code or
    when a policy file has no review section; the shipped policy.yaml turns it on.
    """

    require_receipt: bool = False

    @classmethod
    def from_dict(cls, data: Any) -> ReviewPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise PolicyError("'review' must be a mapping")
        require = data.get("require_receipt", False)
        if not isinstance(require, bool):
            raise PolicyError("'review.require_receipt' must be true or false")
        return cls(require_receipt=require)


@dataclass(frozen=True)
class Policy:
    actions: dict[str, str] = field(default_factory=dict)
    default: str = NEEDS_APPROVAL
    pins: dict[str, str] = field(default_factory=dict)  # task type to route name
    # Cap for the one retry of a reply cut off at max_tokens (the retry doubles the limit).
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    # Output limit of the reviewer call; a reply cut off here is retried under max_output_tokens.
    review_max_tokens: int = DEFAULT_REVIEW_MAX_TOKENS
    commands: CommandPolicy = field(default_factory=CommandPolicy)
    agent: AgentPolicy = field(default_factory=AgentPolicy)
    routing: RoutingPolicy = field(default_factory=RoutingPolicy)
    # Effort per role, plan verifier and risk-triggered review (all opt-in, see roles.py).
    roles: RolesPolicy = field(default_factory=RolesPolicy)
    parallel: ParallelPolicy = field(default_factory=ParallelPolicy)
    # Run a workspace subtask's command done criteria before any worker; skip the worker if they pass.
    precheck: bool = False
    # Lessons from review rejections, used only after operator approval (lessons.py). Off by default.
    lessons: LessonsPolicy = field(default_factory=LessonsPolicy)
    review: ReviewPolicy = field(default_factory=ReviewPolicy)

    def mode_for(self, action_type: str) -> str:
        return self.actions.get(action_type, self.default)

    @classmethod
    def from_dict(cls, data: Any) -> Policy:
        if not isinstance(data, dict):
            raise PolicyError("policy must be a mapping with 'default' and 'actions'")
        default = data.get("default", NEEDS_APPROVAL)
        if default not in MODES:
            raise PolicyError(f"default mode '{default}' must be one of {MODES}")
        actions = data.get("actions") or {}
        if not isinstance(actions, dict):
            raise PolicyError("'actions' must be a mapping of action type to mode")
        for name, mode in actions.items():
            if mode not in MODES:
                raise PolicyError(f"action '{name}': mode '{mode}' must be one of {MODES}")
        pins = data.get("pins") or {}
        if not isinstance(pins, dict) or not all(isinstance(v, str) and v for v in pins.values()):
            raise PolicyError("'pins' must map task types to route names")
        cap = data.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise PolicyError("'max_output_tokens' must be a positive integer")
        review = data.get("review_max_tokens", DEFAULT_REVIEW_MAX_TOKENS)
        if isinstance(review, bool) or not isinstance(review, int) or review < 1:
            raise PolicyError("'review_max_tokens' must be a positive integer")
        precheck = data.get("precheck", False)
        if not isinstance(precheck, bool):
            raise PolicyError("'precheck' must be true or false")
        try:
            roles = RolesPolicy.from_dict(data)
        except RolesPolicyError as exc:
            raise PolicyError(str(exc)) from exc
        try:
            lessons = LessonsPolicy.from_dict(data.get("lessons"))
        except LessonsPolicyError as exc:
            raise PolicyError(str(exc)) from exc
        return cls(
            actions={str(k): str(v) for k, v in actions.items()},
            default=default,
            pins={str(k): v for k, v in pins.items()},
            max_output_tokens=cap,
            review_max_tokens=review,
            commands=CommandPolicy.from_dict(data.get("commands")),
            agent=AgentPolicy.from_dict(data.get("agent")),
            routing=RoutingPolicy.from_dict(data.get("routing")),
            roles=roles,
            parallel=ParallelPolicy.from_dict(data.get("parallel")),
            precheck=precheck,
            lessons=lessons,
            review=ReviewPolicy.from_dict(data.get("review")),
        )


def load_policy(path: str | Path) -> Policy:
    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise PolicyError(f"{path}: invalid YAML: {' '.join(str(exc).split())}") from exc
    return Policy.from_dict(data)


def deny_all(action: ProposedAction) -> ApprovalDecision:
    """Non-interactive default: refuse every action that needs approval."""
    return ApprovalDecision.reject("denied by non-interactive default")


def approve_all(action: ProposedAction) -> ApprovalDecision:
    return ApprovalDecision.approve("approved by --yes")


def make_stdin_approver(
    input_fn: Callable[[str], str] = input, output_fn: Callable[[str], None] = print
) -> ApprovalCallback:
    """Interactive approver. An empty answer or end of input rejects."""

    def approver(action: ProposedAction) -> ApprovalDecision:
        output_fn(f"Approval needed: action '{action.action_type}' in subtask '{action.subtask_id}'")
        for name, text in action.inputs.items():
            output_fn(f"Input from '{name}':\n{text}")
        output_fn("Proposed payload: " + json.dumps(action.payload, indent=2, sort_keys=True))
        while True:
            try:
                choice = input_fn("[a]pprove, [r]eject or [e]dit? ").strip().lower()
            except EOFError:
                return ApprovalDecision.reject("no answer on stdin")
            if choice in ("a", "approve"):
                return ApprovalDecision.approve("approved on stdin")
            if choice in ("", "r", "reject"):
                return ApprovalDecision.reject("rejected on stdin")
            if choice in ("e", "edit"):
                try:
                    raw = input_fn("Fields to change as a JSON object, or plain text for a new prompt: ")
                except EOFError:
                    return ApprovalDecision.reject("no answer on stdin")
                raw = raw.strip()
                try:
                    new_payload = json.loads(raw)
                except ValueError:
                    new_payload = None
                if not isinstance(new_payload, dict):
                    new_payload = {"prompt": raw}
                return ApprovalDecision.edit({**action.payload, **new_payload}, "edited on stdin")
            output_fn("Please answer a, r or e.")

    return approver


class ApprovalGate:
    def __init__(self, policy: Policy, callback: ApprovalCallback = deny_all) -> None:
        self.policy = policy
        self.callback = callback

    def review(self, action: ProposedAction) -> GateResult:
        mode = self.policy.mode_for(action.action_type)
        if mode == FORBIDDEN:
            return GateResult(False, "forbidden", action.payload, "action type is forbidden by policy")
        if mode == AUTO:
            return GateResult(True, "auto", action.payload)
        try:
            with _PROMPT_LOCK:
                decision = self.callback(action)
        except Exception as exc:  # fail closed: a broken approver must not approve
            return GateResult(False, "rejected", action.payload, f"approval callback failed: {exc}")
        if decision.verdict == "approve":
            return GateResult(True, "approved", action.payload, decision.note)
        if decision.verdict == "edit":
            if not isinstance(decision.payload, dict):
                return GateResult(False, "rejected", action.payload, "edit without a payload mapping")
            return GateResult(True, "edited", dict(decision.payload), decision.note)
        return GateResult(False, "rejected", action.payload, decision.note)
