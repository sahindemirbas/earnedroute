"""Choose routes from the roster, the ledger and the user's pins.

Precedence for a task type: an explicit pin in policy.yaml, then the ledger
(demoted routes are skipped), then the roster defaults in tier order. The
same rules validate the orchestrator model's assignments, pick escalation
targets and pick cross-family reviewers.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .ledger import Ledger
from .roster import Roster, Route

REVIEW_TASK_TYPE = "review"


class NoRouteError(RuntimeError):
    """No usable route for a task type."""


class RouteSelector:
    def __init__(
        self,
        roster: Roster,
        *,
        ledger: Ledger | None = None,
        pins: Mapping[str, str] | None = None,
        available_providers: Iterable[str] | None = None,
    ) -> None:
        self.roster = roster
        self.ledger = ledger
        self.pins = dict(pins or {})
        self.available = None if available_providers is None else set(available_providers)
        self.learner = None  # learning.Learner, set by the orchestrator (per-bucket evidence for the planner)

    # basic predicates

    def usable(self, route: Route) -> bool:
        return route.enabled and (self.available is None or route.provider_key in self.available)

    def demoted(self, route: Route, task_type: str) -> bool:
        return self.ledger is not None and self.ledger.is_demoted(route.name, task_type)

    def pinned(self, task_type: str) -> Route | None:
        name = self.pins.get(task_type)
        if name is None or not self.roster.has(name):
            return None
        route = self.roster.get(name)
        if self.usable(route):
            return route
        # The named route is not configured here (for example a live route in mock mode):
        # use the strongest usable route instead, preferring one that lists reasoning.
        usable = [r for r in self.roster.routes if self.usable(r)]
        if not usable:
            return None
        return max(usable, key=lambda r: ("reasoning" in r.default_for, r.tier, r.list_price))

    def candidates(self, task_type: str, exclude: Iterable[str] = ()) -> list[Route]:
        """Usable, non-demoted routes for a task type in preference order."""
        skip = set(exclude)
        ok = [
            r for r in self.roster.by_tier() if self.usable(r) and r.name not in skip and not self.demoted(r, task_type)
        ]
        defaults = [r for r in ok if task_type in r.default_for]
        return defaults + [r for r in ok if task_type not in r.default_for]

    # decisions

    def choose(self, task_type: str, exclude: Iterable[str] = ()) -> tuple[Route, str]:
        """Deterministic fallback choice and where it came from (pin, roster default, other)."""
        if task_type not in self.roster.task_types:
            raise NoRouteError(f"unknown task type '{task_type}'")
        pin = self.pinned(task_type)
        if pin is not None and pin.name not in set(exclude):
            return pin, "pin"
        options = self.candidates(task_type, exclude)
        if not options:
            raise NoRouteError(f"no usable route for task type '{task_type}'")
        route = options[0]
        return route, "roster_default" if task_type in route.default_for else "no_default_available"

    def assignment_errors(self, task_type: str, route_name: str) -> list[str]:
        """Why an orchestrator assignment is not acceptable (empty list if it is)."""
        if task_type not in self.roster.task_types:
            return [f"task_type {task_type!r} is not one of {list(self.roster.task_types)}"]
        if not self.roster.has(route_name):
            return [f"route {route_name!r} is not in the roster"]
        route = self.roster.get(route_name)
        if not route.enabled:
            return [f"route {route_name!r} is disabled"]
        if not self.usable(route):
            return [f"route {route_name!r} uses provider '{route.provider}', which is not configured"]
        pin = self.pins.get(task_type)
        if pin is not None and pin != route_name and self.roster.has(pin) and self.usable(self.roster.get(pin)):
            return [f"task_type {task_type!r} is pinned to route {pin!r} in policy.yaml"]
        if self.demoted(route, task_type) and pin != route_name:
            return [f"route {route_name!r} is demoted for {task_type} by the outcome ledger"]
        return []

    def escalation(self, route: Route, task_type: str, exclude: Iterable[str] = ()) -> Route | None:
        """Next stronger route for the same role: escalate_to if usable, else next tier listing the task type."""
        skip = set(exclude) | {route.name}
        if route.escalate_to and route.escalate_to not in skip:
            target = self.roster.get(route.escalate_to)
            if self.usable(target) and target.tier > route.tier and not self.demoted(target, task_type):
                return target
        for other in self.roster.by_tier():
            if (
                other.tier > route.tier
                and other.name not in skip
                and task_type in other.default_for
                and self.usable(other)
                and not self.demoted(other, task_type)
            ):
                return other
        return None

    def reviewers(self, producer: Route) -> list[Route]:
        """Reviewer chain from families other than the producer's. Never the producer's family."""
        return [r for r in self.candidates(REVIEW_TASK_TYPE) if r.family != producer.family]

    def orchestrator(self) -> Route | None:
        name = self.roster.orchestrator
        if name is None:
            return None
        route = self.roster.get(name)
        return route if self.usable(route) else None


def estimate_tokens(text: str) -> int:
    """Conservative token estimate: one token per three UTF-8 bytes, rounded up."""
    return len(text.encode("utf-8")) // 3 + 1
