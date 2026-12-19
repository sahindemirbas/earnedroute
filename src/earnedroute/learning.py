"""Learned routing: choose a route per (task type, difficulty bucket) from the user's own outcomes.

This is count-based routing, not a trained model. For each route, task type
and difficulty bucket it counts verified outcomes (good and ok are successes,
bad is a failure) plus human feedback labels (just-right is a success,
too-weak a failure). A route's evidence is good enough when it has at least
`min_samples` of them and the Wilson lower bound of its success rate
(one-sided 95%, z = 1.645) is at least `min_success_bound`.

Decision for a subtask the selector assigns (docs/learned-routing.md):

1. A pin in policy.yaml wins.
2. Base choice. With `learned` off: the roster default, as before. With it
   on: the cheapest route below the roster default's price whose evidence is
   good enough; else the roster default, unless the roster default has
   enough evidence and is below the bound, in which case the cheapest more
   expensive route with good enough evidence. Without such evidence the roster
   default stays and the reason says so.
3. Feedback too-strong (learned on): the next subtask in that bucket tries the
   next cheaper route once, as a probe.
4. Probes (`probe_every: N`): when a route is demoted for the task type, every
   Nth eligible subtask goes to it as a probe. Eligible means: not pinned,
   assigned by the selector, and a reviewer of another family is available.
   The counter lives in the database, so this is deterministic.

Labels are stored apart from the outcomes and only combined at decision time,
so removing a label removes its effect.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .approval import RoutingPolicy
from .ledger import BAD, GOOD, OK
from .memory import Memory
from .roster import Route
from .selection import RouteSelector

TOO_STRONG, JUST_RIGHT, TOO_WEAK = "too-strong", "just-right", "too-weak"
LABELS = (TOO_STRONG, JUST_RIGHT, TOO_WEAK)
Z = 1.645  # one-sided 95%


def wilson_lower(successes: int, n: int, z: float = Z) -> float:
    """Lower bound of the Wilson score interval for a success rate. 0.0 without data."""
    if n <= 0:
        return 0.0
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


@dataclass(frozen=True)
class Evidence:
    route: str
    successes: int
    failures: int
    from_feedback: int  # how many of the above came from human labels
    lower_bound: float

    @property
    def n(self) -> int:
        return self.successes + self.failures

    def text(self) -> str:
        fb = f", {self.from_feedback} from feedback" if self.from_feedback else ""
        return f"{self.route} {self.successes}/{self.n} ok{fb}, bound {self.lower_bound:.2f}"


@dataclass
class Decision:
    route: Route
    source: str  # pin, learned, roster_default, no_default_available, probe
    reason: str
    probe: bool = False
    evidence: list[dict[str, Any]] = field(default_factory=list)


class Learner:
    def __init__(self, memory: Memory, policy: RoutingPolicy | None = None) -> None:
        self.memory = memory
        self.policy = policy or RoutingPolicy()

    # evidence

    def evidence(self, task_type: str, bucket: str) -> dict[str, Evidence]:
        counts = self.memory.bucket_counts(task_type, bucket)
        extra: dict[str, list[int]] = {}
        for row in self.memory.feedback(task_type, bucket):
            if row["label"] == JUST_RIGHT:
                extra.setdefault(row["route"], [0, 0])[0] += 1
            elif row["label"] == TOO_WEAK:
                extra.setdefault(row["route"], [0, 0])[1] += 1
        out = {}
        for name in set(counts) | set(extra):
            c = counts.get(name, {})
            plus, minus = extra.get(name, [0, 0])
            ok = c.get(GOOD, 0) + c.get(OK, 0) + plus
            bad = c.get(BAD, 0) + minus
            out[name] = Evidence(name, ok, bad, plus + minus, wilson_lower(ok, ok + bad))
        return out

    def good_enough(self, ev: Evidence | None) -> bool:
        return ev is not None and ev.n >= self.policy.min_samples and ev.lower_bound >= self.policy.min_success_bound

    def proven_poor(self, ev: Evidence | None) -> bool:
        return ev is not None and ev.n >= self.policy.min_samples and ev.lower_bound < self.policy.min_success_bound

    def evidence_line(self, route: str) -> str:
        """Per-bucket evidence of one route, for the orchestrator's roster lines."""
        parts = []
        for name, task_type, bucket, counts in self.memory.all_bucket_counts():
            if name == route:
                ok = counts.get(GOOD, 0) + counts.get(OK, 0)
                n = ok + counts.get(BAD, 0)
                parts.append(f"{task_type}/{bucket} {ok}/{n}")
        return "; ".join(parts) or "none yet"

    # decision

    def decide(
        self, selector: RouteSelector, task_type: str, bucket: str, can_probe: Callable[[Route], bool]
    ) -> Decision:
        pin = selector.pinned(task_type)
        if pin is not None:
            return Decision(pin, "pin", f"pinned to {pin.name} for {task_type} in policy.yaml")
        base = self._base(selector, task_type, bucket)
        if self.policy.learned:
            cheaper = self._too_strong_probe(selector, task_type, bucket, base.route, can_probe)
            if cheaper is not None:
                return cheaper
        if self.policy.probe_every > 0:
            probe = self._probe(selector, task_type, bucket, base.route, can_probe)
            if probe is not None:
                return probe
        return base

    def _base(self, selector: RouteSelector, task_type: str, bucket: str) -> Decision:
        default, source = selector.choose(task_type)
        fallback_reason = {
            "roster_default": f"roster default for {task_type} (fallback, tier {default.tier})",
        }.get(source, f"no usable default for {task_type}; cheapest route not demoted")
        if not self.policy.learned:
            return Decision(default, source, fallback_reason)
        evidence = self.evidence(task_type, bucket)
        listed = [e.__dict__ | {"n": e.n} for e in sorted(evidence.values(), key=lambda e: e.route)]
        options = sorted(selector.candidates(task_type), key=lambda r: (r.list_price, r.tier, r.name))
        mine = evidence.get(default.name)
        for route in options:
            if route.list_price >= default.list_price:
                break
            if self.good_enough(evidence.get(route.name)):
                return Decision(
                    route,
                    "learned",
                    f"learned for {task_type}/{bucket}: "
                    f"{evidence[route.name].text()}, cheaper than roster default {default.name}",
                    evidence=listed,
                )
        if mine is not None and self.proven_poor(mine):
            for route in options:
                if route.list_price > default.list_price and self.good_enough(evidence.get(route.name)):
                    return Decision(
                        route,
                        "learned",
                        f"learned for {task_type}/{bucket}: roster default "
                        f"{mine.text()} is below {self.policy.min_success_bound}; "
                        f"{evidence[route.name].text()}",
                        evidence=listed,
                    )
        need = f"need {self.policy.min_samples} outcomes and bound {self.policy.min_success_bound}"
        seen = ", ".join(e.text() for e in sorted(evidence.values(), key=lambda e: e.route)) or "no outcomes"
        return Decision(
            default,
            source,
            f"{fallback_reason}; not enough evidence in {task_type}/{bucket} ({seen}; {need})",
            evidence=listed,
        )

    def _too_strong_probe(
        self, selector: RouteSelector, task_type: str, bucket: str, base: Route, can_probe: Callable[[Route], bool]
    ) -> Decision | None:
        labels = [
            row
            for row in self.memory.feedback(task_type, bucket)
            if row["label"] == TOO_STRONG and row["route"] == base.name
        ]
        if not labels:
            return None
        cheaper = [r for r in selector.roster.routes if selector.usable(r) and r.list_price < base.list_price]
        if not cheaper:
            return None
        target = max(cheaper, key=lambda r: (r.list_price, r.tier, r.name))  # one step cheaper
        since = max(row["outcome_seq"] for row in labels)
        if self.memory.outcomes_since(target.name, task_type, bucket, since) > 0 or not can_probe(target):
            return None
        return Decision(
            target,
            "probe",
            f"probe: feedback too-strong on {base.name} for {task_type}/{bucket}; "
            f"trying one step cheaper {target.name} with review",
            probe=True,
        )

    def _probe(
        self, selector: RouteSelector, task_type: str, bucket: str, base: Route, can_probe: Callable[[Route], bool]
    ) -> Decision | None:
        demoted = sorted(
            (
                r
                for r in selector.roster.routes
                if selector.usable(r)
                and r.name != base.name
                and selector.demoted(r, task_type)
                and task_type in r.default_for
                and can_probe(r)
            ),
            key=lambda r: (r.list_price, r.tier, r.name),
        )
        if not demoted:
            return None
        count = self.memory.bump_counter(f"probe:{task_type}")
        if count % self.policy.probe_every != 0:
            return None
        target = demoted[0]
        recent = " ".join(selector.ledger.recent(target.name, task_type)) if selector.ledger else ""
        return Decision(
            target,
            "probe",
            f"probe: {target.name} is demoted for {task_type} (last: {recent}); "
            f"eligible subtask {count}, probe_every {self.policy.probe_every}, review on",
            probe=True,
        )
