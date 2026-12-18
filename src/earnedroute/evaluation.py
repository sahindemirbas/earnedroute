"""Small evaluation harness: the same tasks under three routing strategies.

- cheapest:  every task goes to the cheapest enabled route (input plus output price).
- strongest: every task goes to the strongest enabled route (highest tier, then price).
- by_role:   every task goes to the roster default for its task type, the same
             deterministic choice the orchestrator falls back to.

Each task is a single model call scored by programmatic checks (JSON fields,
flagged items, phrases, word limits, or running a model-written Python
function against test cases in a subprocess). There is no review step here.
A reply cut off at max_tokens is recorded as truncated and not scored: it says
the limit was too small, not that the answer was wrong.

Mock mode does not model route quality. The simulated provider returns the
task's reference answer or a wrong answer from a hash, at the same rate for
every route, so mock numbers say nothing about which strategy is better. They
only show that the harness runs end to end.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .planner import find_json
from .providers.base import CompletionRequest, CompletionResponse, Provider, ProviderError
from .providers.mock import MockProvider
from .roster import Roster, Route
from .selection import NoRouteError, RouteSelector

STRATEGIES = ("cheapest", "strongest", "by_role")
CHECK_TYPES = ("json_fields", "flagged_items", "contains_all", "contains_any", "max_words", "python_function")
DEFAULT_TASK_MAX_TOKENS = 800
EVAL_SYSTEM_PROMPT = "Answer exactly in the format the task asks for. Do not add commentary."
SIMULATED_PASS_RATE = 0.75  # same for every route: the simulation does not model quality
CODE_TIMEOUT_S = 10.0

MOCK_NOTICE = (
    "SIMULATED. The mock provider passes or fails each task from a hash at the same rate for every route, "
    "so these numbers do not compare strategies. They show that the harness runs."
)
LIVE_NOTICE = (
    "Live run against the enabled routes in the roster. Costs are computed from the roster prices, which "
    "the operator must verify. A small fixed task set is not a general benchmark."
)

_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*[ \t]*\n?(.*?)```", re.DOTALL)


class EvalTaskError(ValueError):
    """An evaluation task file is invalid."""


@dataclass(frozen=True)
class EvalTask:
    id: str
    task_type: str
    input: str
    checks: tuple[dict[str, Any], ...]
    reference: str
    max_tokens: int = DEFAULT_TASK_MAX_TOKENS


def _parse_task(data: Any, source: str) -> EvalTask:
    if not isinstance(data, dict):
        raise EvalTaskError(f"{source}: task must be a mapping")
    for key in ("id", "task_type", "input", "reference"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise EvalTaskError(f"{source}: '{key}' is required")
    checks = data.get("checks")
    if not isinstance(checks, list) or not checks:
        raise EvalTaskError(f"{source}: 'checks' must be a non-empty list")
    for check in checks:
        if not isinstance(check, dict) or check.get("type") not in CHECK_TYPES:
            raise EvalTaskError(f"{source}: each check needs a type from {CHECK_TYPES}")
        if check["type"] in ("contains_all", "contains_any") and (
                not isinstance(check.get("expected"), list) or not check["expected"]):
            raise EvalTaskError(f"{source}: {check['type']} needs a non-empty 'expected' list")
    return EvalTask(id=data["id"], task_type=data["task_type"], input=data["input"], checks=tuple(checks),
                    reference=data["reference"], max_tokens=int(data.get("max_tokens", DEFAULT_TASK_MAX_TOKENS)))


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


def strip_fences(text: str) -> str:
    """Return the content of the first markdown code fence, or the text unchanged."""
    match = _FENCE_RE.search(text)
    return match.group(1) if match else text


def json_from(text: str) -> Any:
    """Parse the first JSON object or array in a reply, tolerating code fences and prose with braces."""
    return find_json(text, openers="{[", kinds=(dict, list))


def _same(actual: Any, expected: Any) -> bool:
    try:
        return abs(float(actual) - float(expected)) < 1e-6
    except (TypeError, ValueError):
        return str(actual).strip().lower() == str(expected).strip().lower()


OUTPUT_LIMIT_BYTES = 64 * 1024

_RUNNER = """
import json, sys
spec = json.load(open(sys.argv[1]))
namespace = {}
exec(open(sys.argv[2]).read(), namespace)
fn = namespace[spec["function"]]
failures = []
for args, expected in spec["cases"]:
    try:
        got = fn(*args)
    except Exception as exc:
        failures.append(f"{args}: raised {exc.__class__.__name__}")
        continue
    if got != expected and not (isinstance(got, float) and isinstance(expected, (int, float))
                                and abs(got - expected) < 1e-9):
        failures.append(f"{args}: expected {expected!r}, got {got!r}")
with open(sys.argv[3], "w") as out:
    json.dump(failures, out)
"""


def run_python_function(code: str, function: str, cases: list, timeout_s: float = CODE_TIMEOUT_S) -> tuple[bool, str]:
    """Run model-written code against test cases in a separate Python process.

    This executes untrusted code with the user's permissions. The subprocess,
    temp directory and timeout limit accidents, not attacks: it is NOT a
    security sandbox.
    """
    with tempfile.TemporaryDirectory(prefix="earnedroute-eval-") as tmp:
        Path(tmp, "solution.py").write_text(code, encoding="utf-8")
        Path(tmp, "spec.json").write_text(json.dumps({"function": function, "cases": cases}), encoding="utf-8")
        Path(tmp, "runner.py").write_text(_RUNNER, encoding="utf-8")
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        result_path = Path(tmp, "result.json")
        with open(Path(tmp, "stdout.txt"), "wb") as out, open(Path(tmp, "stderr.txt"), "wb") as err:
            proc = subprocess.Popen(
                [sys.executable, "-I", "runner.py", "spec.json", "solution.py", str(result_path)], cwd=tmp,
                env=env, stdout=out, stderr=err, start_new_session=True,
            )
            try:
                returncode = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return False, f"timed out after {timeout_s:.0f} s"
            finally:
                _kill_group(proc)  # also ends children the solution left running
        stderr = _read_head(Path(tmp, "stderr.txt"))
        if returncode != 0:
            last = (stderr.strip().splitlines() or ["no output"])[-1]
            return False, f"code did not run: {last[:200]}"
        try:
            failures = json.loads(_read_head(result_path))
        except (OSError, ValueError):
            return False, "runner produced no result"
    return (not failures, "ok" if not failures else "; ".join(failures[:3]))


def _read_head(path: Path) -> str:
    """Read at most OUTPUT_LIMIT_BYTES of a file written by the child process."""
    with open(path, "rb") as handle:
        return handle.read(OUTPUT_LIMIT_BYTES).decode("utf-8", errors="replace")


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()

def run_check(check: Mapping[str, Any], output: str) -> tuple[bool, str]:
    """Return (passed, reason) for one check against a model output."""
    kind = check["type"]
    if kind == "contains_all":
        missing = [s for s in check["expected"] if str(s).lower() not in output.lower()]
        return (not missing, f"missing {missing}" if missing else "ok")
    if kind == "contains_any":
        # Accepts any of several phrasings, so a correct answer is not failed for its wording.
        found = any(str(s).lower() in output.lower() for s in check["expected"])
        return (found, "ok" if found else f"none of {list(check['expected'])}")
    if kind == "max_words":
        words = len(output.split())
        return (words <= int(check["limit"]), f"{words} words")
    if kind == "python_function":
        return run_python_function(strip_fences(output), check["function"], check["cases"])
    data = json_from(output)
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
    for check in task.checks:
        ok, reason = run_check(check, output)
        if not ok:
            reasons.append(f"{check['type']}: {reason}")
    return not reasons, reasons


# Simulation


class SimulatedEvalProvider(MockProvider):
    """Returns the task reference or a wrong answer, from a hash, at one rate for every route."""

    def __init__(self, tasks: Iterable[EvalTask], seed: str = "earnedroute-eval") -> None:
        super().__init__()
        self.by_input = {t.input: t for t in tasks}
        self.seed = seed
        self.seen: dict[tuple[str, str], int] = {}

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        base = super().complete(request)
        task = self.by_input.get(request.prompt)
        if task is None:
            return base
        key = (request.model, task.id)
        n = self.seen[key] = self.seen.get(key, 0) + 1
        digest = hashlib.sha256(f"{self.seed}|{request.model}|{task.id}|{n}".encode()).digest()
        passed = int.from_bytes(digest[:8], "big") / 2**64 < SIMULATED_PASS_RATE
        text = task.reference if passed else "[simulated wrong answer]"
        return CompletionResponse(text=text, model=base.model, input_tokens=base.input_tokens,
                                  output_tokens=base.output_tokens, latency_ms=base.latency_ms, simulated=True)


def mock_providers(roster: Roster, tasks: Iterable[EvalTask]) -> dict[str, Provider]:
    return {"mock": SimulatedEvalProvider(tasks)} if any(r.provider == "mock" for r in roster.routes) else {}


# Strategies


def _price(route: Route) -> float:
    return route.input_cost_per_mtok + route.output_cost_per_mtok


def select_route(strategy: str, task: EvalTask, selector: RouteSelector) -> Route | None:
    pool = [r for r in selector.roster.routes if selector.usable(r)]
    if not pool:
        return None
    if strategy == "cheapest":
        return min(pool, key=lambda r: (_price(r), r.tier, r.name))
    if strategy == "strongest":
        return max(pool, key=lambda r: (r.tier, _price(r), r.name))
    if strategy == "by_role":
        try:
            return selector.choose(task.task_type)[0]
        except NoRouteError:
            return None
    raise ValueError(f"unknown strategy '{strategy}'")


@dataclass
class TaskResult:
    task_id: str
    strategy: str
    repeat: int
    route: str | None
    passed: bool
    cost_usd: float
    latency_ms: float
    reasons: list[str] = field(default_factory=list)
    output_file: str | None = None
    truncated: bool = False  # cut off at max_tokens: not scored, not a wrong answer


@dataclass
class StrategySummary:
    strategy: str
    runs: int
    passed: int
    cost_usd: float
    latency_ms: float
    truncated: int = 0

    @property
    def scored(self) -> int:
        return self.runs - self.truncated

    @property
    def failed(self) -> int:
        return self.scored - self.passed

    @property
    def success_rate(self) -> float:
        """Pass rate over scored runs; truncated runs are not counted as wrong answers."""
        return self.passed / self.scored if self.scored else 0.0


@dataclass
class EvalReport:
    mode: str
    simulated: bool
    tasks: list[EvalTask]
    results: list[TaskResult]
    repeats: int = 1
    stopped: str | None = None  # set when --max-cost stopped the run early

    @property
    def spent_usd(self) -> float:
        return sum(r.cost_usd for r in self.results)

    def summaries(self) -> list[StrategySummary]:
        out = []
        for strategy in STRATEGIES:
            rows = [r for r in self.results if r.strategy == strategy]
            if rows:
                out.append(StrategySummary(strategy, len(rows), sum(r.passed for r in rows),
                                           sum(r.cost_usd for r in rows), sum(r.latency_ms for r in rows),
                                           sum(r.truncated for r in rows)))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "simulated": self.simulated, "repeats": self.repeats, "stopped": self.stopped,
            "notice": MOCK_NOTICE if self.simulated else LIVE_NOTICE,
            "summary": [{**asdict(s), "failed": s.failed, "success_rate": round(s.success_rate, 4)}
                        for s in self.summaries()],
            "results": [asdict(r) for r in self.results],
            "tasks": [{"id": t.id, "task_type": t.task_type} for t in self.tasks],
        }


def planned_calls(tasks: list[EvalTask], strategies: Iterable[str] = STRATEGIES, repeats: int = 1) -> int:
    return len(tasks) * len(tuple(strategies)) * repeats


def run_evaluation(
    roster: Roster,
    tasks: list[EvalTask],
    providers: Mapping[str, Provider],
    *,
    strategies: Iterable[str] = STRATEGIES,
    simulated: bool,
    repeats: int = 1,
    max_cost_usd: float | None = None,
    output_dir: str | Path | None = None,
) -> EvalReport:
    """Run every task under every strategy `repeats` times; stop early once max_cost_usd is reached."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    selector = RouteSelector(roster, available_providers=providers.keys())
    report = EvalReport("mock" if simulated else "live", simulated, tasks, [], repeats)
    for repeat in range(1, repeats + 1):
        for strategy in strategies:
            for task in tasks:
                if max_cost_usd is not None and report.spent_usd >= max_cost_usd:
                    report.stopped = f"stopped at the cost limit of {max_cost_usd:.4f} USD"
                    return report
                route = select_route(strategy, task, selector)
                result = TaskResult(task.id, strategy, repeat, route.name if route else None, False, 0.0, 0.0)
                report.results.append(result)
                if route is None:
                    result.reasons.append("no route available for this strategy")
                    continue
                request = CompletionRequest(model=route.model_id, prompt=task.input, system=EVAL_SYSTEM_PROMPT,
                                            max_tokens=task.max_tokens, timeout_s=route.timeout_s)
                try:
                    response = providers[route.provider].complete(request)
                except ProviderError as exc:
                    result.reasons.append(f"provider error: {exc}")
                    continue
                result.cost_usd = route.estimate_cost(response.input_tokens, response.output_tokens)
                result.latency_ms = response.latency_ms
                if output_dir is not None:
                    path = Path(output_dir) / report.mode / f"{task.id}__{strategy}__{route.name}__r{repeat}.txt"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(response.text, encoding="utf-8")
                    result.output_file = str(path.relative_to(output_dir))
                if response.truncated:
                    result.truncated = True
                    result.reasons.append(f"truncated at max_tokens={task.max_tokens}: not scored; raise the "
                                          "task's max_tokens")
                    continue
                result.passed, result.reasons = score_output(task, response.text)
    return report


def summary_table(report: EvalReport) -> str:
    head = (f"| {'Strategy':<10} | Runs | Passed | Failed | Truncated | Pass rate (scored) | Total cost USD "
            f"| Total latency s |")
    lines = [head, "|" + "|".join("-" * len(c) for c in head.split("|")[1:-1]) + "|"]
    for s in report.summaries():
        lines.append(f"| {s.strategy:<10} | {s.runs:>4} | {s.passed:>6} | {s.failed:>6} | {s.truncated:>9} | "
                     f"{s.success_rate:>18.0%} | {s.cost_usd:>14.6f} | {s.latency_ms / 1000:>15.2f} |")
    return "\n".join(lines)


def render_markdown(report: EvalReport) -> str:
    title = "Evaluation report (mock mode, simulated)" if report.simulated else "Evaluation report (live)"
    lines = [f"# {title}", "", MOCK_NOTICE if report.simulated else LIVE_NOTICE, ""]
    if report.stopped:
        lines += [f"Partial report: {report.stopped}.", ""]
    lines += [f"Repeats: {report.repeats}.", "", "## Summary", "", summary_table(report), "", "## Per task", ""]
    strategies = [s.strategy for s in report.summaries()]
    lines.append("| Task | Task type | " + " | ".join(strategies) + " |")
    lines.append("|" + "---|" * (2 + len(strategies)))
    for task in report.tasks:
        cells = []
        for strategy in strategies:
            rows = [r for r in report.results if r.task_id == task.id and r.strategy == strategy]
            route = rows[0].route if rows else None
            cut = sum(r.truncated for r in rows)
            cells.append(f"{route or 'n/a'} {sum(r.passed for r in rows)}/{len(rows)}"
                         + (f" ({cut} truncated)" if cut else ""))
        lines.append(f"| {task.id} | {task.task_type} | " + " | ".join(cells) + " |")
    lines += [
        "", "## Method", "",
        "- cheapest and strongest send every task to one fixed route (lowest input plus output price; "
        "highest tier).",
        "- by_role sends each task to the roster default for its task type, the deterministic choice "
        "the orchestrator falls back to.",
        "- Each run is one model call scored by programmatic checks. Coding tasks run the returned "
        "function against test cases in a subprocess; that is not a security sandbox.",
        "- A reply cut off at the task's max_tokens is counted as truncated, not as a failure, and is left "
        "out of the pass rate; it means the output limit was too small.",
        "- This small task set checks the pipeline end to end. It does not separate the models, so it "
        "supports no claim about which strategy is better.",
        "- Regenerate with `python evals/run_eval.py --mock`.", "",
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
