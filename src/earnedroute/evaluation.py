"""Evaluation harness: run a fixed task set under several model selection strategies.

Strategies:
- most_expensive: always the enabled model with the highest list price
- cheapest: always the enabled model with the lowest list price
- routed: the router's choice for the task's capability and difficulty,
  failing over along the router's chain on provider errors

Each task has a programmatic check, so success does not depend on a model
judging itself. In mock mode a SimulatedEvalProvider decides whether an answer
is correct from the example capability scores in the matrix. Those numbers
show that the harness works; they say nothing about real models.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .matrix import ModelMatrix, ModelSpec
from .providers.base import CompletionRequest, CompletionResponse, Provider, ProviderError
from .providers.mock import MockProvider
from .router import NoRouteError, Router, threshold_for

STRATEGIES = ("most_expensive", "cheapest", "routed")
CHECK_TYPES = ("json_fields", "flagged_items", "contains_all", "max_words")
EVAL_SYSTEM_PROMPT = "Answer exactly in the format the task asks for. Do not add commentary."

MOCK_NOTICE = (
    "These numbers come from the simulator's designed behaviour. In mock mode a model answers "
    "correctly with a probability derived from the example capability scores in the model matrix, "
    "and costs and latencies are simulated. They demonstrate that the harness runs and reports; "
    "they are not evidence about any real model. Live results are pending."
)
LIVE_NOTICE = (
    "Live run against the enabled models in the matrix. Costs are computed from the matrix prices, "
    "which the user must verify. A small fixed task set is not a general benchmark."
)


class EvalTaskError(ValueError):
    """An evaluation task file is invalid."""


@dataclass(frozen=True)
class EvalTask:
    id: str
    capability: str
    difficulty: str | float
    input: str
    checks: tuple[dict[str, Any], ...]
    reference: str
    max_tokens: int = 300


def _parse_task(data: Any, source: str) -> EvalTask:
    if not isinstance(data, dict):
        raise EvalTaskError(f"{source}: task must be a mapping")
    for key in ("id", "capability", "input", "reference"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise EvalTaskError(f"{source}: '{key}' is required")
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        raise EvalTaskError(f"{source}: 'checks' must be a non-empty list")
    for check in checks:
        if not isinstance(check, dict) or check.get("type") not in CHECK_TYPES:
            raise EvalTaskError(f"{source}: each check needs a type from {CHECK_TYPES}")
    difficulty = data.get("difficulty", "medium")
    try:
        threshold_for(difficulty)
    except ValueError as exc:
        raise EvalTaskError(f"{source}: {exc}") from exc
    return EvalTask(
        id=data["id"], capability=data["capability"], difficulty=difficulty, input=data["input"],
        checks=tuple(checks), reference=data["reference"], max_tokens=int(data.get("max_tokens", 300)),
    )


def load_tasks(directory: str | Path) -> list[EvalTask]:
    tasks = []
    for path in sorted(Path(directory).glob("*.yaml")):
        with open(path, encoding="utf-8") as handle:
            tasks.append(_parse_task(yaml.safe_load(handle), path.name))
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise EvalTaskError("task ids must be unique")
    if not tasks:
        raise EvalTaskError(f"no tasks found in {directory}")
    return tasks


# Checks


def _json_from(text: str) -> Any:
    start = min((i for i in (text.find("{"), text.find("[")) if i != -1), default=-1)
    if start == -1:
        return None
    end = max(text.rfind("}"), text.rfind("]"))
    try:
        return json.loads(text[start : end + 1])
    except ValueError:
        return None


def _same(actual: Any, expected: Any) -> bool:
    try:
        return abs(float(actual) - float(expected)) < 1e-6
    except (TypeError, ValueError):
        return str(actual).strip().lower() == str(expected).strip().lower()


def run_check(check: Mapping[str, Any], output: str) -> tuple[bool, str]:
    """Return (passed, reason) for one check against a model output."""
    kind = check["type"]
    if kind == "contains_all":
        missing = [s for s in check["expected"] if str(s).lower() not in output.lower()]
        return (not missing, f"missing {missing}" if missing else "ok")
    if kind == "max_words":
        words = len(output.split())
        return (words <= int(check["limit"]), f"{words} words")
    data = _json_from(output)
    if kind == "json_fields":
        if not isinstance(data, dict):
            return False, "no JSON object"
        wrong = [k for k, v in check["expected"].items() if k not in data or not _same(data[k], v)]
        return (not wrong, f"wrong or missing fields {wrong}" if wrong else "ok")
    # flagged_items: the list under `key` (items or item[field]) must equal the expected set
    items = data.get(check["key"]) if isinstance(data, dict) else None
    if not isinstance(items, list):
        return False, f"no list under '{check['key']}'"
    field_name = check.get("field")
    try:
        got = {str(i[field_name] if field_name else i).strip().lower() for i in items}
    except (KeyError, TypeError):
        return False, "list items have the wrong shape"
    want = {str(i).strip().lower() for i in check["expected"]}
    return (got == want, "ok" if got == want else f"expected {sorted(want)}, got {sorted(got)}")


def score_output(task: EvalTask, output: str) -> tuple[bool, list[str]]:
    reasons = []
    passed = True
    for check in task.checks:
        ok, reason = run_check(check, output)
        passed = passed and ok
        if not ok:
            reasons.append(f"{check['type']}: {reason}")
    return passed, reasons


# Simulation


def _unit(*parts: str) -> float:
    digest = hashlib.sha256("\x1f".join(parts).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def simulated_success_probability(score: float, difficulty: str | float) -> float:
    """Designed behaviour: higher score margin over the threshold, more likely correct."""
    margin = score - threshold_for(difficulty)
    return min(0.95, max(0.05, 0.75 + 1.5 * margin))


class SimulatedEvalProvider(Provider):
    """Mock provider for evals: returns the task's reference answer or a wrong one.

    Whether the answer is correct is decided deterministically from the model's
    example capability score and the task difficulty. Token counts and latency
    come from the regular mock provider.
    """

    name = "mock"

    def __init__(self, matrix: ModelMatrix, tasks: Iterable[EvalTask], seed: str = "earnedroute-eval") -> None:
        self.by_model_id = {m.model_id: m for m in matrix.models}
        self.by_prompt = {t.input: t for t in tasks}
        self.seed = seed
        self.base = MockProvider()

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        base = self.base.complete(request)
        task = self.by_prompt.get(request.prompt)
        spec = self.by_model_id.get(request.model)
        if task is None or spec is None:
            return base
        p = simulated_success_probability(spec.score(task.capability), task.difficulty)
        correct = _unit(self.seed, spec.name, task.id) < p
        text = task.reference if correct else f"[simulated wrong answer from {spec.name}]"
        return CompletionResponse(text=text, model=base.model, input_tokens=base.input_tokens,
                                  output_tokens=base.output_tokens, latency_ms=base.latency_ms,
                                  simulated=True)


# Strategies


def _price(spec: ModelSpec) -> float:
    return spec.input_cost_per_mtok + spec.output_cost_per_mtok


def candidates(matrix: ModelMatrix, available_providers: Iterable[str]) -> list[ModelSpec]:
    available = set(available_providers)
    return [m for m in matrix.models if m.enabled and m.provider in available]


def select_chain(strategy: str, task: EvalTask, router: Router, pool: list[ModelSpec]) -> list[ModelSpec]:
    """Models to try for a task, in order. Fixed strategies try exactly one model."""
    if not pool:
        return []
    if strategy == "most_expensive":
        return [max(pool, key=lambda m: (_price(m), m.name))]
    if strategy == "cheapest":
        return [min(pool, key=lambda m: (_price(m), m.name))]
    if strategy == "routed":
        try:
            return router.route(task.capability, task.difficulty, remaining_budget=float("inf"),
                                est_input_tokens=len(task.input) // 4 + 1, est_output_tokens=task.max_tokens)
        except NoRouteError:
            return []
    raise ValueError(f"unknown strategy '{strategy}'")


@dataclass
class TaskResult:
    task_id: str
    strategy: str
    model: str | None
    passed: bool
    cost_usd: float
    latency_ms: float
    attempts: int
    reasons: list[str] = field(default_factory=list)


@dataclass
class StrategySummary:
    strategy: str
    tasks: int
    passed: int
    cost_usd: float
    latency_ms: float

    @property
    def success_rate(self) -> float:
        return self.passed / self.tasks if self.tasks else 0.0


@dataclass
class EvalReport:
    mode: str
    simulated: bool
    tasks: list[EvalTask]
    results: list[TaskResult]

    def summaries(self) -> list[StrategySummary]:
        out = []
        for strategy in STRATEGIES:
            rows = [r for r in self.results if r.strategy == strategy]
            if rows:
                out.append(StrategySummary(strategy, len(rows), sum(r.passed for r in rows),
                                           sum(r.cost_usd for r in rows), sum(r.latency_ms for r in rows)))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "simulated": self.simulated,
            "notice": MOCK_NOTICE if self.simulated else LIVE_NOTICE,
            "summary": [{**asdict(s), "success_rate": round(s.success_rate, 4)} for s in self.summaries()],
            "results": [asdict(r) for r in self.results],
            "tasks": [{"id": t.id, "capability": t.capability, "difficulty": t.difficulty} for t in self.tasks],
        }


def run_task(task: EvalTask, strategy: str, chain: list[ModelSpec], providers: Mapping[str, Provider]) -> TaskResult:
    result = TaskResult(task.id, strategy, None, False, 0.0, 0.0, 0)
    if not chain:
        result.reasons.append("no model available for this strategy")
        return result
    for spec in chain:
        result.attempts += 1
        result.model = spec.name
        request = CompletionRequest(model=spec.model_id, prompt=task.input, system=EVAL_SYSTEM_PROMPT,
                                    max_tokens=task.max_tokens)
        try:
            response = providers[spec.provider].complete(request)
        except ProviderError as exc:
            result.reasons.append(f"{spec.name}: provider error: {exc}")
            continue  # routed chains fail over; fixed strategies have nothing left to try
        result.cost_usd += spec.estimate_cost(response.input_tokens, response.output_tokens)
        result.latency_ms += response.latency_ms
        result.passed, reasons = score_output(task, response.text)
        result.reasons.extend(reasons)
        return result
    return result


def run_evaluation(
    matrix: ModelMatrix,
    tasks: list[EvalTask],
    providers: Mapping[str, Provider],
    *,
    strategies: Iterable[str] = STRATEGIES,
    simulated: bool,
) -> EvalReport:
    router = Router(matrix, available_providers=providers.keys())
    pool = candidates(matrix, providers.keys())
    results = []
    for strategy in strategies:
        for task in tasks:
            chain = select_chain(strategy, task, router, pool)
            results.append(run_task(task, strategy, chain, providers))
    return EvalReport("mock" if simulated else "live", simulated, tasks, results)


def mock_providers(matrix: ModelMatrix, tasks: Iterable[EvalTask]) -> dict[str, Provider]:
    """One simulated provider for every provider name the matrix uses for its mock models."""
    sim = SimulatedEvalProvider(matrix, tasks)
    return {m.provider: sim for m in matrix.models if m.provider == "mock"}


def summary_table(report: EvalReport) -> str:
    head = f"| {'Strategy':<15} | Tasks | Passed | Success rate | Total cost USD | Total latency s |"
    lines = [head, "|" + "|".join("-" * (len(c)) for c in head.split("|")[1:-1]) + "|"]
    for s in report.summaries():
        lines.append(
            f"| {s.strategy:<15} | {s.tasks:>5} | {s.passed:>6} | {s.success_rate:>12.0%} | "
            f"{s.cost_usd:>14.6f} | {s.latency_ms / 1000:>15.2f} |"
        )
    return "\n".join(lines)


def render_markdown(report: EvalReport) -> str:
    title = "Evaluation report (mock mode, simulated)" if report.simulated else "Evaluation report (live)"
    lines = [f"# {title}", "", MOCK_NOTICE if report.simulated else LIVE_NOTICE, ""]
    if report.simulated:
        lines += ["Every number below is simulated.", ""]
    lines += ["## Summary", "", summary_table(report), "", "## Per task", ""]
    strategies = [s.strategy for s in report.summaries()]
    lines.append("| Task | Capability | Difficulty | " + " | ".join(strategies) + " |")
    lines.append("|" + "---|" * (3 + len(strategies)))
    by_key = {(r.task_id, r.strategy): r for r in report.results}
    for task in report.tasks:
        cells = []
        for strategy in strategies:
            r = by_key[(task.id, strategy)]
            cells.append(f"{r.model or 'n/a'} {'pass' if r.passed else 'fail'}")
        lines.append(f"| {task.id} | {task.capability} | {task.difficulty} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "## Method",
        "",
        "- most_expensive and cheapest use one fixed model for every task, chosen by list price "
        "(input plus output price per million tokens) among enabled models.",
        "- routed uses the router: the cheapest model whose capability score clears the task's "
        "difficulty threshold, with failover along its chain on provider errors.",
        "- Each task is scored by programmatic checks (expected JSON fields, expected flagged items, "
        "required phrases, word limits). There is no cross-family review step in the eval.",
        "- Regenerate with `python evals/run_eval.py --mock`.",
        "",
    ]
    return "\n".join(lines)


def write_report(report: EvalReport, out_dir: str | Path, stem: str = "") -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    md = out / f"report{stem}.md"
    js = out / f"results{stem}.json"
    md.write_text(render_markdown(report), encoding="utf-8")
    js.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return md, js

