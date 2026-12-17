"""Load and validate the model capability and cost matrix (models.yaml)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

KNOWN_PROVIDERS = frozenset({"mock", "anthropic", "openai", "gemini", "ollama"})
PLACEHOLDER_ID = "SET-ME"


class MatrixError(ValueError):
    """The model matrix is malformed. The message lists every problem found."""


@dataclass(frozen=True, eq=False)
class ModelSpec:
    """One routable model. Prices are USD per million tokens."""

    name: str
    provider: str
    family: str
    model_id: str
    input_cost_per_mtok: float
    output_cost_per_mtok: float
    scores: dict[str, float] = field(default_factory=dict)
    enabled: bool = True
    price_verified: bool = True
    price_source: str = ""

    def score(self, capability: str) -> float:
        return self.scores.get(capability, 0.0)

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens * self.input_cost_per_mtok + output_tokens * self.output_cost_per_mtok
        ) / 1_000_000


@dataclass(frozen=True)
class ModelMatrix:
    capabilities: tuple[str, ...]
    models: tuple[ModelSpec, ...]

    def get(self, name: str) -> ModelSpec:
        for spec in self.models:
            if spec.name == name:
                return spec
        raise MatrixError(f"unknown model '{name}'")

    def names(self) -> list[str]:
        return [spec.name for spec in self.models]

    def families(self) -> set[str]:
        return {spec.family for spec in self.models}

    def with_providers(self, providers: Iterable[str]) -> ModelMatrix:
        keep = set(providers)
        return ModelMatrix(self.capabilities, tuple(m for m in self.models if m.provider in keep))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def parse_matrix(data: Any) -> ModelMatrix:
    """Validate a decoded YAML mapping and build a ModelMatrix."""
    errors: list[str] = []
    if not isinstance(data, dict):
        raise MatrixError("matrix must be a mapping with 'capabilities' and 'models'")
    caps = data.get("capabilities")
    if not isinstance(caps, list) or not caps or not all(isinstance(c, str) and c for c in caps):
        errors.append("'capabilities' must be a non-empty list of names")
        caps = []
    elif len(set(caps)) != len(caps):
        errors.append("'capabilities' contains duplicates")
    raw_models = data.get("models")
    if not isinstance(raw_models, list) or not raw_models:
        errors.append("'models' must be a non-empty list")
        raw_models = []

    models: list[ModelSpec] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw_models):
        where = f"models[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where}: must be a mapping")
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            where = f"model '{name}'"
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
            errors.append(f"{where}: model_id is still {PLACEHOLDER_ID}, set it or disable the model")

        pricing = entry.get("pricing")
        in_cost = out_cost = 0.0
        verified = True
        source = ""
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

        scores = entry.get("scores")
        clean_scores: dict[str, float] = {}
        if not isinstance(scores, dict) or not scores:
            errors.append(f"{where}: 'scores' must be a non-empty mapping")
        else:
            for cap, value in scores.items():
                if cap not in caps:
                    errors.append(f"{where}: score for unknown capability '{cap}'")
                elif not _is_number(value) or not 0.0 <= value <= 1.0:
                    errors.append(f"{where}: score for '{cap}' must be between 0 and 1")
                else:
                    clean_scores[cap] = float(value)

        models.append(
            ModelSpec(
                name=str(name),
                provider=str(provider),
                family=str(entry.get("family")),
                model_id=str(model_id),
                input_cost_per_mtok=float(in_cost) if _is_number(in_cost) else 0.0,
                output_cost_per_mtok=float(out_cost) if _is_number(out_cost) else 0.0,
                scores=clean_scores,
                enabled=enabled is True,
                price_verified=verified,
                price_source=source,
            )
        )

    if errors:
        raise MatrixError("; ".join(errors))
    return ModelMatrix(capabilities=tuple(caps), models=tuple(models))


def load_matrix(path: str | Path) -> ModelMatrix:
    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise MatrixError(f"{path}: invalid YAML: {exc}") from exc
    return parse_matrix(data)
