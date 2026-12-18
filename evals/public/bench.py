"""Public benchmark harness: Python exercises of the Aider polyglot benchmark in agent mode.

The pieces, in the order a run uses them:

- fetch_archive / extract_python_exercises: download the benchmark at a pinned commit,
  check the archive checksum and unpack only the Python practice exercises into a cache.
- sample_task_ids: the fixed, seeded sample of exercises everybody runs.
- build_job: one exercise becomes an earnedroute workspace job (a job.yaml plus a
  workspace folder with the stub and the test file; the reference solution is left out).
- grade_workspace: the harness's own verdict. The original test file is restored into a
  fresh copy of the final workspace and the tests run there with a timeout.
- run_benchmark: every task under the chosen strategies and repeats, appending one JSON
  line per finished run so an interrupted run can resume.
- wilson_interval, sign_test, render_report: the report.

Model-written code is executed in a subprocess with a timeout. That is not a security sandbox.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from earnedroute.approval import ApprovalDecision, Policy, ProposedAction
from earnedroute.evaluation import STRATEGIES, select_route
from earnedroute.memory import Memory
from earnedroute.orchestrator import Orchestrator, RunResult
from earnedroute.planner import Job, Subtask, load_job
from earnedroute.providers.base import Provider
from earnedroute.roster import Roster
from earnedroute.selection import RouteSelector
from earnedroute.tools import RUN_COMMAND_ACTION

HERE = Path(__file__).resolve().parent
PIN_FILE = HERE / "benchmark.json"
TASK_LIST_FILE = HERE / "task_ids.txt"
FIXTURE_ROOT = HERE / "fixtures"
CACHE_DIR = HERE / ".cache"
EXERCISES_SUBDIR = Path("python") / "exercises" / "practice"
DEFAULT_SAMPLE_SIZE = 30
DEFAULT_SEED = 20261218
GRADE_TIMEOUT_S = 120.0
OUTPUT_LIMIT_BYTES = 64 * 1024
TEST_COMMAND = "python3 -m pytest -q -p no:cacheprovider"
# Files that can change how pytest collects or runs tests. If the agent adds one, grading removes it.
PYTEST_CONFIG_FILES = ("conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
STRATEGY_LABELS = {
    "strongest": "every task on the strongest route (single model, no review, no escalation)",
    "cheapest": "every task on the cheapest route (single model, no review, no escalation)",
    "by_role": "earnedroute routing (roster default for coding, cross-family review, escalation)",
}

MOCK_BANNER = (
    "SIMULATED. These numbers come from the mock provider with scripted agents on three synthetic "
    "toy exercises. They prove only that the pipeline runs end to end. They say nothing about any "
    "model or strategy."
)
SCOPE_NOTE = (
    "What this does and does not show. It shows how often each strategy produced code that passes the "
    "original, unmodified tests of a fixed sample of public Python exercises, at what cost and latency, "
    "on the day of the run, with these model versions and prices. It does not show performance on "
    "other languages, other kinds of work or private code. The sample is small, so the intervals are "
    "wide and a difference that the paired test does not support should be read as no difference. "
    "Public exercises may be in the training data of the models, which can inflate solve rates for "
    "every strategy. The by_role strategy tests the operator's roster defaults, not routing in general."
)


# Pinned benchmark and task list


def load_pin(path: str | Path = PIN_FILE) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def archive_url(pin: Mapping[str, Any]) -> str:
    return f"https://codeload.github.com/{pin['repo']}/tar.gz/{pin['sha']}"


def fetch_archive(url: str, *, client: Any | None = None, timeout_s: float = 120.0) -> bytes:
    """Download an archive with httpx (a client can be passed in, for tests with a mock transport)."""
    import httpx

    own = client is None
    client = client or httpx.Client(timeout=timeout_s, follow_redirects=True)
    try:
        response = client.get(url)
        response.raise_for_status()
        return response.content
    finally:
        if own:
            client.close()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_python_exercises(data: bytes, target: str | Path) -> Path:
    """Unpack python/exercises/practice/* from a GitHub tar.gz into target; returns the practice folder.

    The archive has one top-level folder (repo-sha/). Members outside the Python practice
    exercises, links and paths that would leave the target are skipped."""
    target = Path(target)
    tmp = Path(tempfile.mkdtemp(prefix=".extract-", dir=target.parent if target.parent.exists() else None))
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                parts = Path(member.name).parts
                if len(parts) < 5 or Path(*parts[1:4]) != EXERCISES_SUBDIR:
                    continue
                rel = Path(*parts[1:])
                if rel.is_absolute() or ".." in rel.parts or not (member.isfile() or member.isdir()):
                    continue
                dest = tmp / rel
                if member.isdir():
                    dest.mkdir(parents=True, exist_ok=True)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is not None:
                    dest.write_bytes(source.read())
        if target.exists():
            shutil.rmtree(target)
        tmp.rename(target)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp)
    return target / EXERCISES_SUBDIR


def fetch_benchmark(pin: Mapping[str, Any], cache_dir: str | Path = CACHE_DIR, *, client: Any | None = None,
                    url: str | None = None) -> tuple[Path, str]:
    """Download and unpack the pinned benchmark unless the cache already has it; (practice dir, sha256).

    Raises ValueError when the archive checksum differs from the pinned one."""
    target = Path(cache_dir) / f"polyglot-{pin['sha']}"
    marker = target / "ARCHIVE_SHA256"
    if marker.exists() and (target / EXERCISES_SUBDIR).is_dir():
        return target / EXERCISES_SUBDIR, marker.read_text(encoding="utf-8").strip()
    data = fetch_archive(url or archive_url(pin), client=client)
    digest = sha256_hex(data)
    expected = pin.get("archive_sha256")
    if expected and digest != expected:
        raise ValueError(f"archive checksum {digest} does not match the pinned {expected}; GitHub may have "
                         "changed how it builds archives. Check the content, then update benchmark.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    practice = extract_python_exercises(data, target)
    marker.write_text(digest + "\n", encoding="utf-8")
    return practice, digest


def list_exercises(practice_dir: str | Path) -> list[str]:
    return sorted(p.name for p in Path(practice_dir).iterdir() if (p / ".meta" / "config.json").is_file())


def sample_task_ids(all_ids: Iterable[str], size: int = DEFAULT_SAMPLE_SIZE, seed: int = DEFAULT_SEED) -> list[str]:
    """A seeded shuffle of the sorted ids, first `size` kept, returned sorted."""
    ids = sorted(all_ids)
    random.Random(seed).shuffle(ids)
    return sorted(ids[:size])


def write_task_list(path: str | Path, ids: list[str], *, pin: Mapping[str, Any], seed: int, population: int) -> None:
    header = [f"# Python exercises of {pin['repo']} at {pin['sha']}.",
              f"# {len(ids)} of {population}, chosen by random.Random({seed}).shuffle of the sorted ids,",
              "# first N kept. Regenerate with: python evals/public/fetch_benchmark.py --write-task-list"]
    Path(path).write_text("\n".join(header + ids) + "\n", encoding="utf-8")


def read_task_list(path: str | Path = TASK_LIST_FILE) -> list[str]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


# Exercises and jobs


@dataclass(frozen=True)
class Exercise:
    slug: str
    path: Path
    solution_files: tuple[str, ...]
    test_files: tuple[str, ...]
    instructions: str


def load_exercise(practice_dir: str | Path, slug: str) -> Exercise:
    path = Path(practice_dir) / slug
    config = json.loads((path / ".meta" / "config.json").read_text(encoding="utf-8"))
    files = config.get("files", {})
    docs = [path / ".docs" / name for name in ("introduction.md", "instructions.md", "instructions.append.md")]
    text = "\n\n".join(p.read_text(encoding="utf-8").strip() for p in docs if p.is_file())
    if not files.get("solution") or not files.get("test") or not text:
        raise ValueError(f"exercise {slug}: needs solution and test files and instructions")
    return Exercise(slug, path, tuple(files["solution"]), tuple(files["test"]), text)


def build_job(exercise: Exercise, target: str | Path, *, budget_usd: float = 0.50,
              max_iterations: int = 40) -> Path:
    """Write an earnedroute workspace job for one exercise; returns the job.yaml path.

    The workspace holds the stub, the test file and the instructions. The reference solution
    (.meta/) is never copied."""
    target = Path(target)
    workspace = target / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    for name in exercise.solution_files + exercise.test_files:
        dest = workspace / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(exercise.path / name, dest)
    (workspace / "INSTRUCTIONS.md").write_text(exercise.instructions + "\n", encoding="utf-8")
    tests = ", ".join(exercise.test_files)
    sols = ", ".join(exercise.solution_files)
    goal = (f"Solve the exercise '{exercise.slug}' described in INSTRUCTIONS.md by editing {sols}. "
            f"The tests in {tests} must pass. Do not change {tests}.\n\n{exercise.instructions}")
    job = {
        "name": f"polyglot-python-{exercise.slug}",
        "goal": goal,
        "workspace": "workspace",
        "budget_usd": budget_usd,
        "max_iterations": max_iterations,
        "subtasks": [{
            "id": "solve",
            "task_type": "coding",
            "mode": "agent",
            "prompt": goal,
            "context": f"Solution file: {sols}. Test file: {tests}. Instructions: INSTRUCTIONS.md.",
            "done": [f"{TEST_COMMAND} exits 0"] + [f"the test file {t} is unchanged" for t in exercise.test_files],
        }],
    }
    path = target / "job.yaml"
    path.write_text(yaml.safe_dump(job, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


# Independent grading


@dataclass
class Grade:
    passed: bool
    summary: str
    exit_code: int | None
    test_changed: bool  # the agent modified or deleted a test file
    test_deleted: bool
    removed_config: list[str] = field(default_factory=list)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def run_tests(folder: Path, test_files: Iterable[str], timeout_s: float) -> tuple[int | None, str]:
    """Run pytest on the test files in a subprocess; (exit code or None on timeout, last output line)."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(folder),
           "LANG": os.environ.get("LANG", "C.UTF-8")}
    log = folder.parent / "grade-output.txt"
    with open(log, "wb") as out:
        proc = subprocess.Popen([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *test_files],
                                cwd=folder, env=env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code: int | None = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            _kill_group(proc)
    with open(log, "rb") as handle:
        text = handle.read(OUTPUT_LIMIT_BYTES).decode("utf-8", errors="replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if code is None:
        return None, f"timed out after {timeout_s:g} s"
    last = re.sub(r" in [\d.]+s\b", "", lines[-1].strip("= ")) if lines else "no output"
    return code, last


def grade_workspace(final_workspace: str | Path, exercise: Exercise, timeout_s: float = GRADE_TIMEOUT_S) -> Grade:
    """Grade by the original tests: copy the final workspace, restore the test files, run pytest."""
    final = Path(final_workspace)
    changed = deleted = False
    for name in exercise.test_files:
        current = final / name
        if not current.is_file():
            changed = deleted = True
        elif current.read_bytes() != (exercise.path / name).read_bytes():
            changed = True
    with tempfile.TemporaryDirectory(prefix="earnedroute-grade-") as tmp:
        folder = Path(tmp) / "workspace"
        shutil.copytree(final, folder, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
        removed = []
        for name in PYTEST_CONFIG_FILES:
            if (folder / name).exists() and not (exercise.path / name).exists():
                (folder / name).unlink()
                removed.append(name)
        for name in exercise.test_files:
            dest = folder / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(exercise.path / name, dest)
        code, summary = run_tests(folder, exercise.test_files, timeout_s)
    return Grade(code == 0, summary, code, changed, deleted, removed)


# Running


@dataclass
class BenchResult:
    task_id: str
    strategy: str
    repeat: int
    route: str | None
    routes_used: list[str]
    status: str  # the orchestrator's run status
    solved: bool  # independent grading passed
    grade_summary: str
    test_changed: bool
    test_deleted: bool
    review_status: str  # final review status of the subtask ("disabled" for single-model strategies)
    rejections: int  # reviewer verdicts that failed the work
    escalations: int
    cost_usd: float
    latency_s: float
    error: str | None = None

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.task_id, self.strategy, self.repeat)


def reject_commands_off_list(action: ProposedAction) -> ApprovalDecision:
    """Unattended approval: file edits go ahead, a command that is not on the allow list is refused."""
    if action.action_type == RUN_COMMAND_ACTION:
        return ApprovalDecision.reject("not on the command allow list; the benchmark runs unattended")
    return ApprovalDecision.approve("benchmark run")


def strategy_job(job: Job, strategy: str, roster: Roster, providers: Mapping[str, Provider]) -> tuple[Job, bool]:
    """The job for one strategy and whether review and escalation are on.

    strongest and cheapest pin the subtask to one route (shared select_route from evaluation.py)
    and turn review and escalation off, so they are true single-model baselines. by_role leaves
    the route to earnedroute (roster default, pins) with cross-family review and escalation."""
    if strategy == "by_role":
        return job, True
    selector = RouteSelector(roster, available_providers=providers.keys())
    probe = Subtask(id="probe", prompt="", task_type="coding")
    route = select_route(strategy, probe, selector)  # type: ignore[arg-type]
    if route is None:
        raise ValueError(f"no route available for strategy {strategy}")
    subtasks = tuple(replace(s, route=route.name, reason=f"benchmark strategy {strategy}") for s in job.subtasks)
    return replace(job, subtasks=subtasks), False


def load_results(path: str | Path) -> list[BenchResult]:
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(BenchResult(**json.loads(line)))
    return rows


def run_one(task_id: str, exercise: Exercise, strategy: str, repeat: int, roster: Roster,
            providers: Mapping[str, Provider], policy: Policy, work_dir: Path, *,
            budget_usd: float, grade_timeout_s: float = GRADE_TIMEOUT_S) -> BenchResult:
    run_dir = work_dir / f"{task_id}__{strategy}__r{repeat}"
    if run_dir.exists():
        shutil.rmtree(run_dir)
    job = load_job(build_job(exercise, run_dir / "job", budget_usd=budget_usd))
    job, full = strategy_job(job, strategy, roster, providers)
    counts = {"rejections": 0, "escalations": 0}
    routes: list[str] = []

    def on_event(kind: str, data: dict[str, Any]) -> None:
        if kind == "verdict" and data.get("status") == "failed":
            counts["rejections"] += 1
        elif kind == "escalated":
            counts["escalations"] += 1
        if kind in ("subtask_started", "escalated"):
            name = data.get("to_route") or data.get("route")
            if name and name not in routes:
                routes.append(name)

    start = time.perf_counter()
    with Memory() as memory:  # a fresh ledger per run: runs do not influence each other
        orch = Orchestrator(roster, providers, memory=memory, policy=policy, approval=reject_commands_off_list,
                            sleep=lambda s: None, runs_dir=run_dir / "runs", review_enabled=full,
                            escalation_enabled=full, on_event=on_event)
        try:
            result: RunResult | None = orch.run(job, run_id="bench")
            error = None
        except Exception as exc:  # recorded, the benchmark goes on with the next run
            result, error = None, f"{exc.__class__.__name__}: {exc}"
    latency = time.perf_counter() - start
    if result is None or result.workspace is None:
        return BenchResult(task_id, strategy, repeat, None, routes, "error", False, "not graded", False, False,
                           "not_run", counts["rejections"], counts["escalations"], 0.0, latency, error)
    sub = result.subtasks[0] if result.subtasks else None
    grade = grade_workspace(result.workspace, exercise, grade_timeout_s)
    summary = grade.summary + (f" (removed agent-added {', '.join(grade.removed_config)})"
                               if grade.removed_config else "")
    return BenchResult(task_id, strategy, repeat, sub.route if sub else None, routes or ([sub.route] if sub and
                       sub.route else []), result.status, grade.passed, summary, grade.test_changed,
                       grade.test_deleted, sub.review_status if sub else "not_run", counts["rejections"],
                       counts["escalations"], result.spent_usd, latency, sub.error if sub else None)


@dataclass
class BenchRun:
    results: list[BenchResult]
    task_ids: list[str]
    strategies: tuple[str, ...]
    repeats: int
    stopped: str | None = None
    skipped: int = 0  # runs found in the results file and not repeated


def run_benchmark(task_ids: list[str], practice_dir: str | Path, roster: Roster,
                  providers_for: Callable[[str], Mapping[str, Provider]], policy: Policy, *,
                  results_path: str | Path, work_dir: str | Path, strategies: Iterable[str] = STRATEGIES,
                  repeats: int = 1, max_cost_usd: float | None = None, task_budget_usd: float = 0.50,
                  grade_timeout_s: float = GRADE_TIMEOUT_S,
                  progress: Callable[[str], None] | None = None) -> BenchRun:
    """Run every task under every strategy `repeats` times, appending each finished run to results_path.

    Runs already in results_path are not repeated. max_cost_usd is checked before every run against
    the cost of all runs in the file (this session and earlier ones)."""
    strategies = tuple(strategies)
    unknown = [s for s in strategies if s not in STRATEGIES]
    if unknown or not strategies:
        raise ValueError(f"unknown or empty strategies {unknown}; choose from {STRATEGIES}")
    if repeats < 1:
        raise ValueError("repeats must be at least 1")
    results_path, work_dir = Path(results_path), Path(work_dir)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_results(results_path)
    done = {r.key for r in existing}
    run = BenchRun(list(existing), list(task_ids), strategies, repeats)
    exercises = {t: load_exercise(practice_dir, t) for t in task_ids}
    for repeat in range(1, repeats + 1):
        for strategy in strategies:
            for task_id in task_ids:
                if (task_id, strategy, repeat) in done:
                    run.skipped += 1
                    continue
                spent = sum(r.cost_usd for r in run.results)
                if max_cost_usd is not None and spent >= max_cost_usd:
                    run.stopped = f"stopped at the cost limit of {max_cost_usd:.4f} USD (spent {spent:.4f})"
                    return run
                res = run_one(task_id, exercises[task_id], strategy, repeat, roster, providers_for(task_id),
                              policy, work_dir, budget_usd=task_budget_usd, grade_timeout_s=grade_timeout_s)
                with open(results_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(asdict(res)) + "\n")
                run.results.append(res)
                if progress:
                    progress(f"{task_id} {strategy} r{repeat}: {'solved' if res.solved else 'not solved'} "
                             f"({res.grade_summary}), {res.cost_usd:.4f} USD")
    return run


# Statistics


def wilson_interval(successes: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion (95% by default)."""
    if n <= 0:
        return 0.0, 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def sign_test(only_a: int, only_b: int) -> float:
    """Exact two-sided sign test (exact McNemar) on the discordant pairs; 1.0 when there are none."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    k = min(only_a, only_b)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


@dataclass
class StrategyStats:
    strategy: str
    runs: int
    solved: int
    ci_low: float
    ci_high: float
    cost_usd: float
    latency_s: float
    escalations: int
    rejections: int
    reviewed: int  # runs with a final review verdict (passed or failed)
    false_accepts: int  # review passed, independent grading failed
    false_rejects: int  # final review failed, independent grading passed
    test_changed: int
    errors: int

    @property
    def rate(self) -> float:
        return self.solved / self.runs if self.runs else 0.0


def strategy_stats(results: list[BenchResult], strategy: str) -> StrategyStats:
    rows = [r for r in results if r.strategy == strategy]
    solved = sum(r.solved for r in rows)
    low, high = wilson_interval(solved, len(rows))
    reviewed = [r for r in rows if r.review_status in ("passed", "failed")]
    return StrategyStats(
        strategy, len(rows), solved, low, high, sum(r.cost_usd for r in rows), sum(r.latency_s for r in rows),
        sum(r.escalations for r in rows), sum(r.rejections for r in rows), len(reviewed),
        sum(r.review_status == "passed" and not r.solved for r in rows),
        sum(r.review_status == "failed" and r.solved for r in rows),
        sum(r.test_changed for r in rows), sum(r.status == "error" for r in rows))


def paired(results: list[BenchResult], a: str, b: str) -> dict[str, Any]:
    """Pairs are (task, repeat) runs that both strategies finished."""
    by = {(r.task_id, r.repeat, r.strategy): r.solved for r in results}
    keys = sorted({(t, rep) for t, rep, s in by if s == a} & {(t, rep) for t, rep, s in by if s == b})
    both = sum(by[(t, rep, a)] and by[(t, rep, b)] for t, rep in keys)
    only_a = sum(by[(t, rep, a)] and not by[(t, rep, b)] for t, rep in keys)
    only_b = sum(by[(t, rep, b)] and not by[(t, rep, a)] for t, rep in keys)
    return {"a": a, "b": b, "pairs": len(keys), "both": both, "only_a": only_a, "only_b": only_b,
            "neither": len(keys) - both - only_a - only_b, "p_value": sign_test(only_a, only_b)}


# Report


def _routes_line(strategy: str, results: list[BenchResult], roster: Roster | None) -> str:
    names = sorted({n for r in results if r.strategy == strategy for n in r.routes_used})
    if roster is not None:
        names = [f"{n} ({roster.get(n).provider}/{roster.get(n).model_id})" if roster.has(n) else n for n in names]
    return ", ".join(names) or "none"


def summary_table(run: BenchRun) -> str:
    head = ("| Strategy | Solved/runs | Rate | Wilson 95% | Cost USD | USD/run | Mean s/run | Escalations "
            "| Rejections | False accepts | False rejects | Test changed | Errors |")
    lines = [head, "|" + "---|" * (head.count("|") - 1)]
    for strategy in run.strategies:
        s = strategy_stats(run.results, strategy)
        if not s.runs:
            continue
        rev = s.reviewed > 0
        lines.append(
            f"| {strategy} | {s.solved}/{s.runs} | {s.rate:.0%} | {s.ci_low:.2f}-{s.ci_high:.2f} | {s.cost_usd:.4f} "
            f"| {s.cost_usd / s.runs:.4f} | {s.latency_s / s.runs:.2f} | {s.escalations} | {s.rejections} "
            f"| {s.false_accepts if rev else 'n/a'} | {s.false_rejects if rev else 'n/a'} | {s.test_changed} "
            f"| {s.errors} |")
    return "\n".join(lines)


def render_report(run: BenchRun, *, simulated: bool, pin: Mapping[str, Any], roster: Roster | None = None,
                  source: str = "", date: str | None = None) -> str:
    date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    title = "Public benchmark report (mock mode, simulated)" if simulated else "Public benchmark report (live)"
    lines = [f"# {title}", ""]
    if simulated:
        lines += [f"**{MOCK_BANNER}**", ""]
    if run.stopped:
        lines += [f"Partial report: {run.stopped}.", ""]
    tasks_run = sorted({r.task_id for r in run.results if r.task_id in run.task_ids})
    lines += [
        f"- Benchmark: {pin['repo']} at {pin['sha']}, Python exercises{source}",
        f"- Date: {date}",
        f"- Sample size: {len(run.task_ids)} tasks ({len(tasks_run)} with at least one finished run)",
        f"- Repeats: {run.repeats}",
        f"- Strategies: {', '.join(run.strategies)}",
    ]
    for strategy in run.strategies:
        lines.append(f"- Routes used by {strategy}: {_routes_line(strategy, run.results, roster)}")
    lines += ["", "## Summary", "", summary_table(run), "",
              "Solved means the original tests passed in the harness's own run. Rejections count failed "
              "reviewer verdicts. A false accept is a run whose final review passed but whose grading failed; a "
              "false reject is a run whose final review failed but whose grading passed. Both are n/a for the "
              "single-model strategies, which run without review. Test changed counts runs where the agent "
              "modified or deleted the test file; grading always uses the original file.", "",
              "## Paired comparison", "",
              "Pairs are runs of the same task and repeat. The p-value is an exact two-sided sign test "
              "(exact McNemar) on the pairs where only one strategy solved the task.", "",
              "| A | B | Pairs | Both | Only A | Only B | Neither | p |", "|---|---|---|---|---|---|---|---|"]
    strategies = [s for s in run.strategies if any(r.strategy == s for r in run.results)]
    for i, a in enumerate(strategies):
        for b in strategies[i + 1:]:
            p = paired(run.results, a, b)
            lines.append(f"| {a} | {b} | {p['pairs']} | {p['both']} | {p['only_a']} | {p['only_b']} "
                         f"| {p['neither']} | {p['p_value']:.4f} |")
    lines += ["", "## Per task", "", "| Task | " + " | ".join(strategies) + " |",
              "|" + "---|" * (1 + len(strategies))]
    for task in run.task_ids:
        cells = []
        for s in strategies:
            rows = [r for r in run.results if r.task_id == task and r.strategy == s]
            cells.append(f"{sum(r.solved for r in rows)}/{len(rows)}" if rows else "n/a")
        lines.append(f"| {task} | " + " | ".join(cells) + " |")
    lines += ["", "## Method", ""]
    lines += [f"- {s}: {STRATEGY_LABELS[s]}." for s in run.strategies]
    lines += [
        "- Each run is an earnedroute workspace job built from one exercise: the instructions are the goal, the "
        "done criteria are that the test command exits 0 and the test file is unchanged. The reference "
        "solution is never copied into the workspace.",
        "- Grading: the harness copies the final workspace, restores the original test file, removes pytest "
        "configuration files the agent added, and runs pytest with a timeout. Only this decides solved.",
        "- Every run starts with an empty ledger, so earlier runs do not change routing in later ones.",
        "- Model-written code runs in a subprocess with a timeout. That is not a security sandbox.",
        "", "## What this does and does not show", "", SCOPE_NOTE, ""]
    return "\n".join(lines)


def report_dict(run: BenchRun, *, simulated: bool, pin: Mapping[str, Any], date: str | None = None) -> dict[str, Any]:
    strategies = [s for s in run.strategies if any(r.strategy == s for r in run.results)]
    return {
        "simulated": simulated, "notice": MOCK_BANNER if simulated else SCOPE_NOTE,
        "benchmark": dict(pin), "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "task_ids": run.task_ids, "repeats": run.repeats, "strategies": list(run.strategies),
        "stopped": run.stopped,
        "summary": [{**asdict(strategy_stats(run.results, s)), "rate": round(strategy_stats(run.results, s).rate, 4)}
                    for s in strategies],
        "paired": [paired(run.results, a, b) for i, a in enumerate(strategies) for b in strategies[i + 1:]],
        "results": [asdict(r) for r in run.results],
    }


def write_report(run: BenchRun, out_dir: str | Path, *, simulated: bool, pin: Mapping[str, Any],
                 roster: Roster | None = None, source: str = "") -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    md, js = out / "report.md", out / "report.json"
    md.write_text(render_report(run, simulated=simulated, pin=pin, roster=roster, source=source), encoding="utf-8")
    js.write_text(json.dumps(report_dict(run, simulated=simulated, pin=pin), indent=2) + "\n", encoding="utf-8")
    return md, js
