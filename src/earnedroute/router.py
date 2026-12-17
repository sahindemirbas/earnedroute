"""Pick a model for a subtask from the capability and cost matrix.

Rule: among enabled models on available providers, keep those whose score for
the required capability clears the difficulty threshold, then order them from
cheapest to most expensive for the estimated token use. The first entry is the
choice; the rest of the list is the failover chain (upward in cost, or
sideways to another family at a similar price).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping

from .matrix import ModelMatrix, ModelSpec

DEFAULT_THRESHOLDS: dict[str, float] = {"low": 0.6, "medium": 0.75, "high": 0.85}

NO_CAPABLE_MODEL = "no_capable_model"
OVER_BUDGET = "over_budget"


class NoRouteError(Exception):
    """No model can take the subtask. `reason` is NO_CAPABLE_MODEL or OVER_BUDGET."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def estimate_tokens(text: str) -> int:
    """Rough token estimate (4 characters per token), used only for budgeting."""
    return max(1, math.ceil(len(text) / 4))


def threshold_for(difficulty: str | float, thresholds: Mapping[str, float] | None = None) -> float:
    table = DEFAULT_THRESHOLDS if thresholds is None else thresholds
    if isinstance(difficulty, str):
        if difficulty not in table:
            raise ValueError(f"unknown difficulty '{difficulty}', expected one of {sorted(table)}")
        return float(table[difficulty])
    if isinstance(difficulty, bool) or not isinstance(difficulty, (int, float)):
        raise ValueError(f"difficulty must be a level name or a number, got {difficulty!r}")
    if not 0.0 <= float(difficulty) <= 1.0:
        raise ValueError(f"numeric difficulty must be between 0 and 1, got {difficulty}")
    return float(difficulty)


class Router:
    def __init__(
        self,
        matrix: ModelMatrix,
        *,
        thresholds: Mapping[str, float] | None = None,
        available_providers: Iterable[str] | None = None,
    ) -> None:
        self.matrix = matrix
        self.thresholds = dict(DEFAULT_THRESHOLDS if thresholds is None else thresholds)
        self.available_providers = None if available_providers is None else set(available_providers)

    def usable(self, spec: ModelSpec) -> bool:
        if not spec.enabled:
            return False
        return self.available_providers is None or spec.provider in self.available_providers

    def route(
        self,
        capability: str,
        difficulty: str | float,
        *,
        remaining_budget: float | None = None,
        est_input_tokens: int = 1000,
        est_output_tokens: int = 500,
        exclude_models: Iterable[str] = (),
        exclude_families: Iterable[str] = (),
    ) -> list[ModelSpec]:
        """Return the ordered candidate chain, cheapest capable model first."""
        threshold = threshold_for(difficulty, self.thresholds)
        skip_models = set(exclude_models)
        skip_families = set(exclude_families)
        capable = [
            spec
            for spec in self.matrix.models
            if self.usable(spec)
            and spec.name not in skip_models
            and spec.family not in skip_families
            and spec.score(capability) >= threshold
        ]
        if not capable:
            extra = ""
            if skip_families:
                extra += f" outside families {sorted(skip_families)}"
            if skip_models:
                extra += f" excluding {sorted(skip_models)}"
            raise NoRouteError(
                NO_CAPABLE_MODEL,
                f"no available model scores >= {threshold:.2f} for '{capability}'{extra}",
            )

        def cost(spec: ModelSpec) -> float:
            return spec.estimate_cost(est_input_tokens, est_output_tokens)

        capable.sort(key=lambda spec: (cost(spec), -spec.score(capability), spec.name))
        if remaining_budget is not None:
            affordable = [spec for spec in capable if cost(spec) <= remaining_budget]
            if not affordable:
                cheapest = capable[0]
                raise NoRouteError(
                    OVER_BUDGET,
                    f"cheapest capable model {cheapest.name} needs about {cost(cheapest):.6f} USD, "
                    f"only {remaining_budget:.6f} USD left",
                )
            capable = affordable
        return capable
