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
CHECK_TYPES = (
    "json_fields",
    "flagged_items",
    "contains_all",
    "contains_any",
    "not_contains",
    "max_words",
    "min_words",
    "python_function",
    "json_records",
    "defects",
)
SUITES = {"smoke": ("tasks",), "hard": ("tasks_hard",), "all": ("tasks", "tasks_hard")}
DEFAULT_SUITE = "smoke"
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
HONESTY_NOTES = (
    "The task set was written by the repository owner with model assistance. It is small, and the results "
    "describe these tasks, these prompts and these model versions on the day of the run, nothing more.",
    "Each cell rests on few runs (the count is printed next to every rate), so differences between strategies "
    "are indicative only and no strategy is shown to be better.",
    "by_role uses the operator's roster defaults, which are assumptions; the comparison tests those "
    "assumptions, it does not prove them.",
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
    suite: str = DEFAULT_SUITE
    naive: str | None = None  # a plausible wrong answer that must fail; never given to any provider


def _parse_task(data: Any, source: str, suite: str = DEFAULT_SUITE) -> EvalTask:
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
            not isinstance(check.get("expected"), list) or not check["expected"]
        ):
            raise EvalTaskError(f"{source}: {check['type']} needs a non-empty 'expected' list")
        if check["type"] in ("json_records", "defects") and (
            not isinstance(check.get("expected"), list) or not check.get("key")
        ):
            raise EvalTaskError(f"{source}: {check['type']} needs 'key' and an 'expected' list")
        if check["type"] == "json_records" and not check.get("match_on"):
            raise EvalTaskError(f"{source}: json_records needs 'match_on'")
    task_suite = data.get("suite", suite)
    if task_suite not in ("smoke", "hard"):
        raise EvalTaskError(f"{source}: suite must be smoke or hard")
    naive = data.get("naive")
    if naive is not None and (not isinstance(naive, str) or not naive.strip()):
        raise EvalTaskError(f"{source}: 'naive' must be a non-empty string when present")
    return EvalTask(
        id=data["id"],
        task_type=data["task_type"],
        input=data["input"],
        checks=tuple(checks),
        reference=data["reference"],
        max_tokens=int(data.get("max_tokens", DEFAULT_TASK_MAX_TOKENS)),
        suite=task_suite,
        naive=naive,
    )


def load_tasks(directory: str | Path, suite: str = DEFAULT_SUITE) -> list[EvalTask]:
    tasks = []
    for path in sorted(Path(directory).glob("*.yaml")):
        with open(path, encoding="utf-8") as handle:
            tasks.append(_parse_task(yaml.safe_load(handle), path.name, suite))
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise EvalTaskError("task ids must be unique")
    if not tasks:
        raise EvalTaskError(f"no tasks found in {directory}")
    return tasks


def load_suite(evals_dir: str | Path, suite: str = DEFAULT_SUITE) -> list[EvalTask]:
    """Load the tasks of a suite: smoke (pipeline check), hard (meant to separate models) or all."""
    if suite not in SUITES:
        raise EvalTaskError(f"unknown suite '{suite}'; choose from {tuple(SUITES)}")
    tasks: list[EvalTask] = []
    for folder in SUITES[suite]:
        tasks += load_tasks(Path(evals_dir) / folder, "hard" if folder == "tasks_hard" else "smoke")
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise EvalTaskError("task ids must be unique across suites")
    return tasks


# Checks


def strip_fences(text: str) -> str:
    """Return the content of the first markdown code fence, or the text unchanged."""
    match = _FENCE_RE.search(text)
    return match.group(1) if match else text


def json_from(text: str) -> Any:
    """Parse the first JSON object or array in a reply, tolerating code fences and prose with braces."""
    return find_json(text, openers="{[", kinds=(dict, list))


def _same(actual: Any, expected: Any, tolerance: float = 1e-6) -> bool:
    if isinstance(expected, list):
        if not isinstance(actual, list):
            return False
        return {str(a).strip().lower() for a in actual} == {str(e).strip().lower() for e in expected}
    if expected is None or actual is None:
        return actual is None and expected is None
    if isinstance(actual, bool) or isinstance(expected, bool):
        return str(actual).strip().lower() == str(expected).strip().lower()
    try:
        return abs(float(actual) - float(expected)) <= tolerance + 1e-9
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
    try:
        got = json.loads(json.dumps(got))  # tuples compare equal to lists, as in the JSON test cases
    except (TypeError, ValueError):
        pass
    if got != expected and not (isinstance(got, float) and isinstance(expected, (int, float))
                                and abs(got - expected) < 1e-9):
        failures.append(f"{args}: expected {expected!r}, got {got!r}")
with open(sys.argv[3], "w") as out:
    json.dump({"failures": failures, "failed": len(failures), "total": len(spec["cases"])}, out)
"""


def run_python_function(code: str, function: str, cases: list, timeout_s: float = CODE_TIMEOUT_S) -> tuple[bool, str]:
    """Run model-written code against test cases; (all passed, reason). See run_python_cases."""
    passed, total, reason = run_python_cases(code, function, cases, timeout_s)
    return passed == total and reason == "ok", reason


def run_python_cases(code: str, function: str, cases: list, timeout_s: float = CODE_TIMEOUT_S) -> tuple[int, int, str]:
    """Run model-written code against test cases in a separate Python process; (passed, total, reason).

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
                [sys.executable, "-I", "runner.py", "spec.json", "solution.py", str(result_path)],
                cwd=tmp,
                env=env,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            try:
                returncode = proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return 0, len(cases), f"timed out after {timeout_s:.0f} s"
            finally:
                _kill_group(proc)  # also ends children the solution left running
        stderr = _read_head(Path(tmp, "stderr.txt"))
        if returncode != 0:
            last = (stderr.strip().splitlines() or ["no output"])[-1]
            return 0, len(cases), f"code did not run: {last[:200]}"
        try:
            result = json.loads(_read_head(result_path))
            failures, failed = result["failures"], int(result["failed"])
        except (OSError, ValueError, KeyError, TypeError):
            return 0, len(cases), "runner produced no result"
    reason = "ok" if not failed else f"{failed} of {len(cases)} cases failed: " + "; ".join(failures[:3])
    return len(cases) - failed, len(cases), reason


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
    passed, reason, _ = run_check_scored(check, output)
    return passed, reason


def _ref_number(value: Any) -> int | None:
    match = re.search(r"\d+", str(value))
    return int(match.group()) if match else None


def run_check_scored(check: Mapping[str, Any], output: str) -> tuple[bool, str, float]:
    """Return (passed, reason, score) where score in [0, 1] is the fraction of items the check matched."""
    kind = check["type"]
    if kind == "contains_all":
        missing = [s for s in check["expected"] if str(s).lower() not in output.lower()]
        return (not missing, f"missing {missing}" if missing else "ok", 1 - len(missing) / len(check["expected"]))
    if kind == "contains_any":
        # Accepts any of several phrasings, so a correct answer is not failed for its wording.
        found = any(str(s).lower() in output.lower() for s in check["expected"])
        return found, "ok" if found else f"none of {list(check['expected'])}", float(found)
    if kind == "not_contains":
        present = [s for s in check["expected"] if str(s).lower() in output.lower()]
        return not present, f"must not contain {present}" if present else "ok", float(not present)
    if kind in ("max_words", "min_words"):
        words = len(output.split())
        ok = words <= int(check["limit"]) if kind == "max_words" else words >= int(check["limit"])
        return ok, f"{words} words", float(ok)
    if kind == "python_function":
        passed, total, reason = run_python_cases(strip_fences(output), check["function"], check["cases"])
        ok = passed == total and reason == "ok"
        return ok, reason, passed / total if total else float(ok)
    data = json_from(output)
    if kind == "json_fields":
        if not isinstance(data, dict):
            return False, "no JSON object", 0.0
        tol = float(check.get("tolerance", 1e-6))
        wrong = [k for k, v in check["expected"].items() if k not in data or not _same(data[k], v, tol)]
        return (
            not wrong,
            f"wrong or missing fields {wrong}" if wrong else "ok",
            1 - len(wrong) / len(check["expected"]),
        )
    items = data.get(check["key"]) if isinstance(data, dict) else None
    if not isinstance(items, list):
        return False, f"no list under '{check['key']}'", 0.0
    if kind == "json_records":
        return _records(check, items)
    if kind == "defects":
        return _defects(check, items)
    # flagged_items: the list under `key` (items or item[field]) must equal the expected set
    field_name = check.get("field")
    try:
        got = {str(i[field_name] if field_name else i).strip().lower() for i in items}
    except (KeyError, TypeError):
        return False, "list items have the wrong shape", 0.0
    want = {str(i).strip().lower() for i in check["expected"]}
    ok = got == want
    return ok, "ok" if ok else f"expected {sorted(want)}, got {sorted(got)}", float(ok)


def _records(check: Mapping[str, Any], items: list) -> tuple[bool, str, float]:
    """Field by field match of records keyed by `match_on`; one extra item: no unexpected records."""
    key, tol = check["match_on"], float(check.get("tolerance", 1e-6))
    got = {str(i.get(key)).strip().lower(): i for i in items if isinstance(i, dict)}
    total = matched = 0
    problems = []
    for want in check["expected"]:
        rid = str(want[key]).strip().lower()
        fields = [f for f in want if f != key]
        total += 1 + len(fields)
        rec = got.get(rid)
        if rec is None:
            problems.append(f"missing record {want[key]}")
            continue
        matched += 1
        for f in fields:
            if _same(rec.get(f), want[f], tol):
                matched += 1
            else:
                problems.append(f"{want[key]}.{f}: expected {want[f]!r}, got {rec.get(f)!r}")
    expected_ids = {str(w[key]).strip().lower() for w in check["expected"]}
    extra = [i for i in items if not isinstance(i, dict) or str(i.get(key)).strip().lower() not in expected_ids]
    total += 1
    if extra:
        problems.append(f"{len(extra)} unexpected records")
    else:
        matched += 1
    return not problems, "ok" if not problems else "; ".join(problems[:4]), matched / total


def _defects(check: Mapping[str, Any], items: list) -> tuple[bool, str, float]:
    """Each planted defect must be named by a finding at one of its refs (and, if given, with one of its
    keywords). Extra findings cost nothing, except a finding at a `clean` ref: that is a false alarm."""
    field_name = check.get("field", "ref")
    findings = []
    for item in items:
        ref = item.get(field_name) if isinstance(item, dict) else item
        findings.append((_ref_number(ref), json.dumps(item).lower() if isinstance(item, dict) else str(item).lower()))
    problems, matched = [], 0
    for defect in check["expected"]:
        refs = {int(r) for r in defect["refs"]}
        words = [str(w).lower() for w in defect.get("keywords", [])]
        hit = any(ref in refs and (not words or any(w in text for w in words)) for ref, text in findings)
        matched += hit
        if not hit:
            problems.append(f"missed {defect.get('name', sorted(refs))}")
    clean = [int(r) for r in check.get("clean", [])]
    for ref in clean:
        if any(found == ref for found, _ in findings):
            problems.append(f"false alarm at {ref}")
        else:
            matched += 1
    total = len(check["expected"]) + len(clean)
    return not problems, "ok" if not problems else "; ".join(problems), matched / total


def score_detail(task: EvalTask, output: str) -> tuple[bool, float, list[str]]:
    """(passed, score, reasons): passed needs every check; score is the mean of the check scores."""
    reasons, scores = [], []
    for check in task.checks:
        ok, reason, score = run_check_scored(check, output)
        scores.append(score)
        if not ok:
            reasons.append(f"{check['type']}: {reason}")
    return not reasons, sum(scores) / len(scores), reasons


def score_output(task: EvalTask, output: str) -> tuple[bool, list[str]]:
    passed, _, reasons = score_detail(task, output)
    return passed, reasons


# Simulation


class SimulatedEvalProvider(MockProvider):
    """Returns the task reference or a wrong answer from a hash that ignores the route.

    The naive answers of the hard suite are never used here."""

    def __init__(self, tasks: Iterable[EvalTask], seed: str = "earnedroute-eval") -> None:
        super().__init__()
        self.by_input = {t.input: t for t in tasks}
        self.seed = seed

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        base = super().complete(request)
        task = self.by_input.get(request.prompt)
        if task is None:
            return base
        # The hash depends on the task only, so every route and every repeat gets the same pass or fail:
        # strategies differ only in cost, and the simulated numbers cannot look like a quality result.
        digest = hashlib.sha256(f"{self.seed}|{task.id}".encode()).digest()
        passed = int.from_bytes(digest[:8], "big") / 2**64 < SIMULATED_PASS_RATE
        text = task.reference if passed else "[simulated wrong answer]"
        return CompletionResponse(
            text=text,
            model=base.model,
            input_tokens=base.input_tokens,
            output_tokens=base.output_tokens,
            latency_ms=base.latency_ms,
            simulated=True,
        )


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
    score: float = 0.0  # fraction of test cases, items or checks matched (0 when not scored)


@dataclass
class StrategySummary:
    strategy: str
    runs: int
    passed: int
    cost_usd: float
    latency_ms: float
    truncated: int = 0
    score_sum: float = 0.0

    @property
    def mean_score(self) -> float:
        """Mean partial score over scored runs."""
        return self.score_sum / self.scored if self.scored else 0.0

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
    suite: str = DEFAULT_SUITE

    @property
    def spent_usd(self) -> float:
        return sum(r.cost_usd for r in self.results)

    def summaries(self, task_type: str | None = None) -> list[StrategySummary]:
        types = {t.id: t.task_type for t in self.tasks}
        out = []
        for strategy in STRATEGIES:
            rows = [
                r
                for r in self.results
                if r.strategy == strategy and (task_type is None or types.get(r.task_id) == task_type)
            ]
            if rows:
                out.append(_summarise(strategy, rows))
        return out

    def task_types(self) -> list[str]:
        return sorted({t.task_type for t in self.tasks})

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "simulated": self.simulated,
            "repeats": self.repeats,
            "stopped": self.stopped,
            "notice": MOCK_NOTICE if self.simulated else LIVE_NOTICE,
            "suite": self.suite,
            "summary": [_summary_dict(s) for s in self.summaries()],
            "by_task_type": {tt: [_summary_dict(s) for s in self.summaries(tt)] for tt in self.task_types()},
            "results": [asdict(r) for r in self.results],
            "tasks": [{"id": t.id, "task_type": t.task_type} for t in self.tasks],
        }


def _summarise(strategy: str, rows: list[TaskResult]) -> StrategySummary:
    return StrategySummary(
        strategy,
        len(rows),
        sum(r.passed for r in rows),
        sum(r.cost_usd for r in rows),
        sum(r.latency_ms for r in rows),
        sum(r.truncated for r in rows),
        sum(r.score for r in rows if not r.truncated),
    )


def _summary_dict(s: StrategySummary) -> dict[str, Any]:
    return {
        **asdict(s),
        "scored": s.scored,
        "failed": s.failed,
        "success_rate": round(s.success_rate, 4),
        "mean_score": round(s.mean_score, 4),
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
    suite: str = DEFAULT_SUITE,
) -> EvalReport:
    """Run every task under every strategy `repeats` times; stop early once max_cost_usd is reached."""
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    strategies = tuple(strategies)
    unknown = [s for s in strategies if s not in STRATEGIES]
    if unknown or not strategies:
        raise ValueError(f"unknown or empty strategies {unknown}; choose from {STRATEGIES}")
    selector = RouteSelector(roster, available_providers=providers.keys())
    report = EvalReport("mock" if simulated else "live", simulated, tasks, [], repeats, suite=suite)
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
                request = CompletionRequest(
                    model=route.model_id,
                    prompt=task.input,
                    system=EVAL_SYSTEM_PROMPT,
                    max_tokens=task.max_tokens,
                    timeout_s=route.timeout_s,
                )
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
                    result.reasons.append(
                        f"truncated at max_tokens={task.max_tokens}: not scored; raise the task's max_tokens"
                    )
                    continue
                result.passed, result.score, result.reasons = score_detail(task, response.text)
    return report


def _rate(s: StrategySummary) -> str:
    return f"{s.passed}/{s.scored} ({s.success_rate:.0%})" if s.scored else "0/0 (n/a)"


def summary_table(report: EvalReport) -> str:
    head = (
        f"| {'Strategy':<10} | Runs | Truncated | Passed/scored (rate) | Mean score (n) | Total cost USD "
        f"| Total latency s |"
    )
    lines = [head, "|" + "|".join("-" * len(c) for c in head.split("|")[1:-1]) + "|"]
    for s in report.summaries():
        lines.append(
            f"| {s.strategy:<10} | {s.runs:>4} | {s.truncated:>9} | {_rate(s):>20} | "
            f"{f'{s.mean_score:.2f} ({s.scored})':>14} | {s.cost_usd:>14.6f} | {s.latency_ms / 1000:>15.2f} |"
        )
    return "\n".join(lines)


def task_type_tables(report: EvalReport) -> str:
    """Pass rate and mean score per task type and strategy, with the run count behind every cell."""
    strategies = [s.strategy for s in report.summaries()]
    out = []
    for title, cell in (
        ("Pass rate (passed/scored)", _rate),
        ("Mean score (scored runs)", lambda s: f"{s.mean_score:.2f} (n={s.scored})"),
    ):
        out += [
            f"### {title}",
            "",
            "| Task type | Tasks | " + " | ".join(strategies) + " |",
            "|" + "---|" * (2 + len(strategies)),
        ]
        for tt in report.task_types():
            by = {s.strategy: s for s in report.summaries(tt)}
            n_tasks = sum(t.task_type == tt for t in report.tasks)
            out.append(
                f"| {tt} | {n_tasks} | " + " | ".join(cell(by[st]) if st in by else "n/a" for st in strategies) + " |"
            )
        out.append("")
    return "\n".join(out).rstrip("\n")


def render_markdown(report: EvalReport) -> str:
    title = "Evaluation report (mock mode, simulated)" if report.simulated else "Evaluation report (live)"
    lines = [f"# {title}", "", MOCK_NOTICE if report.simulated else LIVE_NOTICE, ""]
    if report.stopped:
        lines += [f"Partial report: {report.stopped}.", ""]
    lines += [
        f"Suite: {report.suite}. Tasks: {len(report.tasks)}. Repeats: {report.repeats}.",
        "",
        "## Summary",
        "",
        summary_table(report),
        "",
        "## By task type",
        "",
        task_type_tables(report),
        "",
        "## Per task",
        "",
        "Each cell: route, passed/runs, mean score.",
        "",
    ]
    strategies = [s.strategy for s in report.summaries()]
    lines.append("| Task | Task type | " + " | ".join(strategies) + " |")
    lines.append("|" + "---|" * (2 + len(strategies)))
    for task in report.tasks:
        cells = []
        for strategy in strategies:
            rows = [r for r in report.results if r.task_id == task.id and r.strategy == strategy]
            route = rows[0].route if rows else None
            cut = sum(r.truncated for r in rows)
            scored = [r.score for r in rows if not r.truncated]
            mean = f" {sum(scored) / len(scored):.2f}" if scored else ""
            cells.append(
                f"{route or 'n/a'} {sum(r.passed for r in rows)}/{len(rows)}{mean}"
                + (f" ({cut} truncated)" if cut else "")
            )
        lines.append(f"| {task.id} | {task.task_type} | " + " | ".join(cells) + " |")
    suite_flag = "" if report.suite == DEFAULT_SUITE else f" --suite {report.suite}"
    lines += [
        "",
        "## Method",
        "",
        "- cheapest and strongest send every task to one fixed route (lowest input plus output price; highest tier).",
        "- by_role sends each task to the roster default for its task type, the deterministic choice "
        "the orchestrator falls back to.",
        "- Each run is one model call scored by programmatic checks. Coding tasks run the returned "
        "function against test cases in a subprocess; that is not a security sandbox.",
        "- Pass means every check passed. The score is the fraction matched: test cases for coding, fields "
        "for extraction, planted defects and clean items for review, checks for the other types.",
        "- A reply cut off at the task's max_tokens is counted as truncated, not as a failure, and is left "
        "out of the pass rate and the mean score; it means the output limit was too small.",
    ]
    if report.suite == "smoke":
        lines.append(
            "- The smoke suite checks the pipeline end to end. It does not separate the models, so it "
            "supports no claim about which strategy is better."
        )
    lines += [f"- {note}" for note in HONESTY_NOTES]
    lines += [f"- Regenerate with `python evals/run_eval.py --mock{suite_flag}`.", ""]
    return "\n".join(lines)


def report_stem(suite: str, simulated: bool) -> str:
    """File name suffix: report.md for the smoke mock run, report_hard_live.md for a live hard run."""
    return ("" if suite == DEFAULT_SUITE else f"_{suite}") + ("" if simulated else "_live")


def write_report(report: EvalReport, out_dir: str | Path, stem: str = "") -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    md = out / f"report{stem}.md"
    js = out / f"results{stem}.json"
    md.write_text(render_markdown(report), encoding="utf-8")
    js.write_text(json.dumps(report.to_dict(), indent=2) + "\n", encoding="utf-8")
    return md, js
