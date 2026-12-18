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
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

AUTO = "auto"
NEEDS_APPROVAL = "needs_approval"
FORBIDDEN = "forbidden"
MODES = (AUTO, NEEDS_APPROVAL, FORBIDDEN)
DEFAULT_MAX_OUTPUT_TOKENS = 4000  # cap for the retry of a reply cut off at max_tokens
DEFAULT_REVIEW_MAX_TOKENS = 1500  # output limit of the cross-family review call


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


@dataclass(frozen=True)
class Policy:
    actions: dict[str, str] = field(default_factory=dict)
    default: str = NEEDS_APPROVAL
    pins: dict[str, str] = field(default_factory=dict)  # task type to route name
    # Cap for the one retry of a reply cut off at max_tokens (the retry doubles the limit).
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    # Output limit of the reviewer call; a reply cut off here is retried under max_output_tokens.
    review_max_tokens: int = DEFAULT_REVIEW_MAX_TOKENS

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
        return cls(actions={str(k): str(v) for k, v in actions.items()}, default=default,
                   pins={str(k): v for k, v in pins.items()}, max_output_tokens=cap, review_max_tokens=review)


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
