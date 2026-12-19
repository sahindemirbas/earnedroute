"""Load and validate the role roster (roster.yaml).

A route is one model as the operator uses it: a provider, a model id, a family,
a tier (1 is the cheapest and weakest, higher tiers are stronger), a price, a
plain-language description of what it is for and what to avoid, and the task
types it is the default for. There are no numeric capability scores: the
descriptions are read by the orchestrator model, the `default_for` lists drive
the deterministic fallback, and the outcome ledger corrects both over time.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .roles import ROSTER_ROLES, RolesPolicyError, parse_route_effort

KNOWN_PROVIDERS = frozenset(
    {
        "mock",
        "anthropic",
        "openai",
        "gemini",
        "ollama",
        "openai_compatible",
        "openai-codex",
        "anthropic-oauth",
        "antigravity",
    }
)
BILLING_MODES = ("metered", "subscription")
PLACEHOLDER_ID = "SET-ME"
TASK_TYPES = ("extraction", "classification", "reasoning", "drafting", "coding", "review")
DEFAULT_TIMEOUT_S = 60.0


class RosterError(ValueError):
    """The roster is malformed. The message lists every problem found."""


@dataclass(frozen=True, eq=False)
class Route:
    """One routable model. Prices are USD per million tokens."""

    name: str
    provider: str
    family: str
    model_id: str
    tier: int
    input_cost_per_mtok: float
    output_cost_per_mtok: float
    use_for: str = ""
    avoid: str = ""
    default_for: tuple[str, ...] = ()
    escalate_to: str | None = None
    enabled: bool = True
    timeout_s: float = DEFAULT_TIMEOUT_S
    price_verified: bool = True
    price_source: str = ""
    base_url: str | None = None  # custom endpoint (OpenAI-compatible gateways, local servers)
    api_key_env: str | None = None  # environment variable holding this route's key
    effort: dict[str, str] = field(default_factory=dict, compare=False)  # role to effort override
    # "subscription": paid by a flat plan, no per-token price; cost shows as 0 but tokens are still counted.
    billing: str = "metered"

    @property
    def provider_key(self) -> str:
        """Routes with their own endpoint or key get their own provider instance."""
        return f"{self.provider}:{self.name}" if (self.base_url or self.api_key_env) else self.provider

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens * self.input_cost_per_mtok + output_tokens * self.output_cost_per_mtok) / 1_000_000

    @property
    def list_price(self) -> float:
        return self.input_cost_per_mtok + self.output_cost_per_mtok


@dataclass(frozen=True)
class Roster:
    task_types: tuple[str, ...]
    routes: tuple[Route, ...]
    orchestrator: str | None = None
    notes: str = ""
    roles: dict[str, str] = field(default_factory=dict)  # role (plan_verifier, security_reviewer) to route
    _index: dict[str, Route] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        self._index.update({r.name: r for r in self.routes})

    def get(self, name: str) -> Route:
        try:
            return self._index[name]
        except KeyError:
            raise RosterError(f"unknown route '{name}'") from None

    def has(self, name: str) -> bool:
        return name in self._index

    def names(self) -> list[str]:
        return [r.name for r in self.routes]

    def families(self) -> set[str]:
        return {r.family for r in self.routes}

    def by_tier(self) -> list[Route]:
        """Routes from cheapest to strongest tier, then by list price, then name."""
        return sorted(self.routes, key=lambda r: (r.tier, r.list_price, r.name))

    def defaults_for(self, task_type: str) -> list[Route]:
        """Routes listing the task type in default_for, in the order the default is picked.

        The deterministic default is the first of these: the lowest tier, then the
        lowest list price, then the name. The order of routes in the file and of
        entries in default_for does not matter. Stronger routes that also list the
        task type are where escalation goes.
        """
        return [r for r in self.by_tier() if task_type in r.default_for]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _text(entry: dict, key: str, where: str, errors: list[str]) -> str:
    value = entry.get(key, "")
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where}: '{key}' must be a non-empty description")
        return ""
    return " ".join(value.split())


def parse_roster(data: Any) -> Roster:
    """Validate a decoded YAML mapping and build a Roster."""
    if not isinstance(data, dict):
        raise RosterError("roster must be a mapping with 'routes'")
    errors: list[str] = []
    extra = data.get("extra_task_types") or []
    if not isinstance(extra, list) or not all(isinstance(t, str) and t for t in extra):
        errors.append("'extra_task_types' must be a list of names")
        extra = []
    task_types = tuple(dict.fromkeys([*TASK_TYPES, *extra]))
    raw = data.get("routes")
    if not isinstance(raw, list) or not raw:
        raise RosterError("'routes' must be a non-empty list")

    routes: list[Route] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"routes[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            where = f"route '{name}'"
            if name in seen:
                errors.append(f"{where}: duplicate name")
            seen.add(name)
        else:
            errors.append(f"{where}: missing 'name'")
        for key in ("provider", "family"):
            if not isinstance(entry.get(key), str) or not entry.get(key):
                errors.append(f"{where}: missing '{key}'")
        provider = entry.get("provider")
        if isinstance(provider, str) and provider and provider not in KNOWN_PROVIDERS:
            errors.append(f"{where}: unknown provider '{provider}'")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool):
            errors.append(f"{where}: 'enabled' must be true or false")
        model_id = entry.get("model_id", name)
        if not isinstance(model_id, str) or not model_id:
            errors.append(f"{where}: 'model_id' must be a string")
        elif model_id == PLACEHOLDER_ID and enabled is True:
            errors.append(f"{where}: model_id is still {PLACEHOLDER_ID}, set it or disable the route")
        tier = entry.get("tier")
        if isinstance(tier, bool) or not isinstance(tier, int) or tier < 1:
            errors.append(f"{where}: 'tier' must be a positive integer (1 is the cheapest)")
            tier = 1
        if "scores" in entry:
            errors.append(f"{where}: numeric 'scores' are not used; describe the route in use_for and avoid")
        use_for = _text(entry, "use_for", where, errors)
        avoid = _text(entry, "avoid", where, errors)
        default_for = entry.get("default_for") or []
        if not isinstance(default_for, list) or not all(isinstance(t, str) for t in default_for):
            errors.append(f"{where}: 'default_for' must be a list of task types")
            default_for = []
        for task_type in default_for:
            if task_type not in task_types:
                errors.append(f"{where}: unknown task type '{task_type}' in default_for")
        escalate_to = entry.get("escalate_to")
        if escalate_to is not None and (not isinstance(escalate_to, str) or not escalate_to):
            errors.append(f"{where}: 'escalate_to' must be a route name")
            escalate_to = None
        timeout = entry.get("timeout_s", DEFAULT_TIMEOUT_S)
        if not _is_number(timeout) or timeout <= 0:
            errors.append(f"{where}: 'timeout_s' must be a positive number of seconds")
            timeout = DEFAULT_TIMEOUT_S

        base_url = entry.get("base_url")
        api_key_env = entry.get("api_key_env")
        for key, value in (("base_url", base_url), ("api_key_env", api_key_env)):
            if value is not None and (not isinstance(value, str) or not value):
                errors.append(f"{where}: '{key}' must be a non-empty string")
        if provider == "openai_compatible" and not base_url:
            errors.append(f"{where}: provider openai_compatible needs 'base_url'")
        if provider == "mock" and (base_url or api_key_env):
            errors.append(f"{where}: mock routes take no base_url or api_key_env")

        try:
            effort = parse_route_effort(entry.get("effort"), where)
        except RolesPolicyError as exc:
            errors.append(str(exc))
            effort = {}

        billing = entry.get("billing", "metered")
        if billing not in BILLING_MODES:
            errors.append(f"{where}: 'billing' must be one of {', '.join(BILLING_MODES)}")
            billing = "metered"
        pricing = entry.get("pricing")
        if pricing is None and billing == "subscription":
            pricing = {"input_per_mtok": 0.0, "output_per_mtok": 0.0, "source": "subscription"}
        in_cost = out_cost = 0.0
        verified, source = True, ""
        if not isinstance(pricing, dict):
            errors.append(f"{where}: missing 'pricing' mapping")
        else:
            for key in ("input_per_mtok", "output_per_mtok"):
                value = pricing.get(key)
                if not _is_number(value) or value < 0:
                    errors.append(f"{where}: pricing.{key} must be a non-negative number")
            in_cost = pricing.get("input_per_mtok", 0.0)
            out_cost = pricing.get("output_per_mtok", 0.0)
            verified = bool(pricing.get("verified", True))
            source = str(pricing.get("source", ""))

        routes.append(
            Route(
                name=str(name),
                provider=str(provider),
                family=str(entry.get("family")),
                model_id=str(model_id),
                tier=tier,
                input_cost_per_mtok=float(in_cost) if _is_number(in_cost) else 0.0,
                output_cost_per_mtok=float(out_cost) if _is_number(out_cost) else 0.0,
                use_for=use_for,
                avoid=avoid,
                default_for=tuple(default_for),
                escalate_to=escalate_to,
                enabled=enabled is True,
                timeout_s=float(timeout),
                price_verified=verified,
                price_source=source,
                base_url=base_url if isinstance(base_url, str) else None,
                api_key_env=api_key_env if isinstance(api_key_env, str) else None,
                effort=effort,
                billing=billing,
            )
        )

    names = {r.name for r in routes}
    for route in routes:
        if route.escalate_to is not None:
            if route.escalate_to not in names:
                errors.append(f"route '{route.name}': escalate_to names unknown route '{route.escalate_to}'")
            elif route.escalate_to == route.name:
                errors.append(f"route '{route.name}': cannot escalate to itself")
    orchestrator = data.get("orchestrator")
    if orchestrator is not None and orchestrator not in names:
        errors.append(f"orchestrator names unknown route '{orchestrator}'")
    roles = data.get("roles") or {}
    if not isinstance(roles, dict):
        errors.append("'roles' must map roles to route names")
        roles = {}
    for role, target in roles.items():
        if role not in ROSTER_ROLES:
            errors.append(f"roles: unknown role '{role}' (roles: {', '.join(ROSTER_ROLES)})")
        elif target not in names:
            errors.append(f"roles: {role} names unknown route '{target}'")
    if errors:
        raise RosterError("; ".join(errors))
    return Roster(
        task_types=task_types,
        routes=tuple(routes),
        orchestrator=orchestrator,
        notes=" ".join(str(data.get("notes") or "").split()),
        roles={str(k): str(v) for k, v in roles.items()},
    )


def load_roster(path: str | Path) -> Roster:
    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise RosterError(f"{path}: invalid YAML: {exc}") from exc
    return parse_roster(data)


def providers_in(roster: Roster, enabled_only: bool = True) -> set[str]:
    return {r.provider for r in roster.routes if r.enabled or not enabled_only}


def route_names(routes: Iterable[Route]) -> list[str]:
    return [r.name for r in routes]


def check_roster(roster: Roster) -> list[str]:
    """Problems that do not stop loading but will hurt routing. Empty list means the roster looks usable."""
    from .selection import RouteSelector  # local import: selection imports this module

    sel = RouteSelector(roster)
    enabled = [r for r in roster.routes if r.enabled]
    warnings: list[str] = []
    if not enabled:
        return ["no route is enabled"]
    top_tier = max(r.tier for r in enabled)
    for task_type in roster.task_types:
        listing = [r for r in roster.defaults_for(task_type) if r.enabled]
        if not listing:
            warnings.append(
                f"task type '{task_type}': no enabled route lists it in default_for "
                "(the fallback will use the cheapest route)"
            )
            continue
        # Tier then price decide the default; only a tie on both leaves it to name order.
        tied = [r for r in listing if (r.tier, r.list_price) == (listing[0].tier, listing[0].list_price)]
        if len(tied) > 1:
            names = ", ".join(r.name for r in tied)
            warnings.append(
                f"task type '{task_type}': routes with the same tier and price list it in "
                f"default_for ({names}); the default is '{tied[0].name}' only by name order, so "
                "keep one or pin it in policy.yaml"
            )
    for r in enabled:
        if not sel.reviewers(r):
            warnings.append(
                f"route '{r.name}': no enabled reviewer from a different family than "
                f"'{r.family}', so its output will be marked unreviewed"
            )
        if r.tier < top_tier and r.default_for and all(sel.escalation(r, t) is None for t in r.default_for):
            warnings.append(
                f"route '{r.name}': no escalation target (set escalate_to or add a stronger route for its task types)"
            )
        if (
            r.provider not in ("mock", "ollama")
            and r.billing != "subscription"
            and (not r.price_verified or r.list_price == 0)
        ):
            warnings.append(f"route '{r.name}': price missing or unverified, cost and budget figures will be wrong")
    if roster.orchestrator is None:
        warnings.append("no 'orchestrator' route: goal-only jobs need one; declared jobs still run")
    elif not roster.get(roster.orchestrator).enabled:
        warnings.append(f"orchestrator route '{roster.orchestrator}' is disabled")
    return warnings
