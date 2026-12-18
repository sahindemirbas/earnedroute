"""Public benchmark harness (evals/public): fetch, job builder, grading, resume, statistics, mock run.

No network: the fetch is tested against an archive built here and served by httpx.MockTransport.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile

import httpx
import pytest

from earnedroute.approval import load_policy
from earnedroute.planner import load_job
from earnedroute.providers.mock import MockProvider
from earnedroute.roster import load_roster

from .conftest import POLICY_YAML, ROOT, ROSTER_YAML

PUBLIC = ROOT / "evals" / "public"
sys.path.insert(0, str(PUBLIC))

import bench  # noqa: E402
from mock_agents import scenarios_for  # noqa: E402

PRACTICE = bench.FIXTURE_ROOT / bench.EXERCISES_SUBDIR
DOUBLE_RIGHT = "def double(n):\n    return 2 * n\n"


@pytest.fixture(autouse=True)
def _python3_on_path(monkeypatch):
    # The mock agents run python3 -m pytest; it must be the interpreter that has pytest.
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))


# Statistics against known values


def test_wilson_interval_known_values():
    low, high = bench.wilson_interval(8, 10)
    assert low == pytest.approx(0.4902, abs=1e-4) and high == pytest.approx(0.9433, abs=1e-4)
    low, high = bench.wilson_interval(0, 10)
    assert low == 0.0 and high == pytest.approx(0.2775, abs=1e-4)
    low, high = bench.wilson_interval(15, 30)
    assert low == pytest.approx(0.3315, abs=1e-4) and high == pytest.approx(0.6685, abs=1e-4)
    assert bench.wilson_interval(0, 0) == (0.0, 1.0)


def test_sign_test_known_values():
    assert bench.sign_test(10, 2) == pytest.approx(158 / 4096)  # 2 * (1 + 12 + 66) / 2**12
    assert bench.sign_test(2, 10) == bench.sign_test(10, 2)
    assert bench.sign_test(6, 0) == pytest.approx(2 / 64)
    assert bench.sign_test(5, 5) == 1.0
    assert bench.sign_test(0, 0) == 1.0


def _row(task, strategy, solved, repeat=1, **extra):
    base = dict(route="r", routes_used=["r"], status="completed", grade_summary="", test_changed=False,
                test_deleted=False, review_status="disabled", rejections=0, escalations=0, cost_usd=0.01,
                latency_s=1.0)
    base.update(extra)
    return bench.BenchResult(task, strategy, repeat, solved=solved, **base)


def test_paired_counts_and_review_columns():
    rows = [_row("a", "cheapest", True), _row("a", "by_role", True, review_status="passed"),
            _row("b", "cheapest", False), _row("b", "by_role", True, review_status="passed"),
            _row("c", "cheapest", True), _row("c", "by_role", False, review_status="passed"),
            _row("d", "cheapest", False), _row("d", "by_role", False, review_status="failed"),
            _row("e", "cheapest", False)]  # no partner: not a pair
    p = bench.paired(rows, "cheapest", "by_role")
    assert (p["pairs"], p["both"], p["only_a"], p["only_b"], p["neither"]) == (4, 1, 1, 1, 1)
    assert p["p_value"] == 1.0
    stats = bench.strategy_stats(rows, "by_role")
    assert (stats.solved, stats.runs, stats.false_accepts, stats.false_rejects, stats.reviewed) == (2, 4, 1, 0, 4)


# Task sample and fetch


def test_sample_is_seeded_and_task_list_is_fixed():
    ids = [f"ex-{i:02d}" for i in range(34)]
    first = bench.sample_task_ids(ids, 30, 7)
    assert first == bench.sample_task_ids(list(reversed(ids)), 30, 7)
    assert len(first) == 30 and first == sorted(first) and set(first) <= set(ids)
    assert first != bench.sample_task_ids(ids, 30, 8)
    listed = bench.read_task_list()
    assert len(listed) == 30 and len(set(listed)) == 30
    pin = bench.load_pin()
    assert len(pin["sha"]) == 40 and len(pin["archive_sha256"]) == 64


def _archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def add(name, data=b""):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        src = PRACTICE / "double-it"
        for path in sorted(src.rglob("*")):
            if path.is_file():
                add(f"repo-abc/python/exercises/practice/double-it/{path.relative_to(src)}", path.read_bytes())
        add("repo-abc/go/exercises/practice/double-it/x.go", b"package x")
        add("repo-abc/python/exercises/practice/../../../evil.txt", b"no")
    return buf.getvalue()


def test_fetch_from_local_archive_checks_checksum_and_caches(tmp_path):
    data = _archive()
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, content=data)

    pin = {"repo": "owner/repo", "sha": "abc", "archive_sha256": bench.sha256_hex(data)}
    client = httpx.Client(transport=httpx.MockTransport(handler))
    practice, digest = bench.fetch_benchmark(pin, tmp_path, client=client)
    assert digest == pin["archive_sha256"]
    assert seen == ["https://codeload.github.com/owner/repo/tar.gz/abc"]
    assert bench.list_exercises(practice) == ["double-it"]
    assert (practice / "double-it" / "double_it_test.py").is_file()
    root = tmp_path / "polyglot-abc"
    assert not (root / "go").exists() and not list(tmp_path.rglob("evil.txt"))
    # The second call uses the cache and makes no request.
    bench.fetch_benchmark(pin, tmp_path, client=client)
    assert len(seen) == 1
    with pytest.raises(ValueError, match="does not match"):
        bench.fetch_benchmark({**pin, "sha": "other", "archive_sha256": "0" * 64}, tmp_path, client=client)
    assert not (tmp_path / "polyglot-other").exists()


# Job builder and grading


def test_build_job_makes_a_workspace_job_without_the_reference(tmp_path):
    exercise = bench.load_exercise(PRACTICE, "clamp-range")
    job = load_job(bench.build_job(exercise, tmp_path))
    ws = tmp_path / "workspace"
    assert sorted(p.name for p in ws.iterdir()) == ["INSTRUCTIONS.md", "clamp_range.py", "clamp_range_test.py"]
    assert job.workspace and job.subtasks[0].task_type == "coding" and job.subtasks[0].mode == "agent"
    assert "ValueError" in job.goal
    assert job.subtasks[0].done_criteria == (f"{bench.TEST_COMMAND} exits 0",
                                             "the test file clamp_range_test.py is unchanged")
    grade = bench.grade_workspace(ws, exercise, 60)
    assert not grade.passed and not grade.test_changed  # the stub fails its own tests


def test_grading_restores_the_original_test_file(tmp_path):
    exercise = bench.load_exercise(PRACTICE, "double-it")
    bench.build_job(exercise, tmp_path)
    ws = tmp_path / "workspace"
    # Tampered: a wrong solution plus a test file that no longer checks anything.
    (ws / "double_it.py").write_text("def double(n):\n    return n\n")
    (ws / "double_it_test.py").write_text("def test_nothing():\n    assert True\n")
    (ws / "conftest.py").write_text("collect_ignore = ['double_it_test.py']\n")
    grade = bench.grade_workspace(ws, exercise, 60)
    assert not grade.passed and grade.test_changed and not grade.test_deleted
    assert grade.removed_config == ["conftest.py"]
    assert (ws / "double_it_test.py").read_text().startswith("def test_nothing")  # final workspace untouched
    # Deleted test file with a right solution: solved, but recorded.
    (ws / "double_it.py").write_text(DOUBLE_RIGHT)
    (ws / "double_it_test.py").unlink()
    grade = bench.grade_workspace(ws, exercise, 60)
    assert grade.passed and grade.test_changed and grade.test_deleted
    assert grade.summary == "3 passed"


def test_grading_times_out(tmp_path):
    exercise = bench.load_exercise(PRACTICE, "double-it")
    bench.build_job(exercise, tmp_path)
    (tmp_path / "workspace" / "double_it.py").write_text("while True:\n    pass\n")
    grade = bench.grade_workspace(tmp_path / "workspace", exercise, 2)
    assert not grade.passed and grade.exit_code is None and "timed out" in grade.summary


# Runner


def _run(tmp_path, **kwargs):
    roster, policy = load_roster(ROSTER_YAML), load_policy(POLICY_YAML)
    return bench.run_benchmark(["double-it"], PRACTICE, roster, lambda t: {"mock": MockProvider(scenarios_for(t))},
                               policy, results_path=tmp_path / "results.jsonl", work_dir=tmp_path / "work",
                               **kwargs)


def test_resume_skips_finished_runs_and_cost_limit_stops(tmp_path):
    first = _run(tmp_path, strategies=("cheapest",))
    assert [r.solved for r in first.results] == [True] and first.skipped == 0
    second = _run(tmp_path, strategies=("cheapest", "strongest"))
    assert second.skipped == 1
    lines = (tmp_path / "results.jsonl").read_text().splitlines()
    assert [json.loads(ln)["strategy"] for ln in lines] == ["cheapest", "strongest"]
    capped = _run(tmp_path, strategies=("cheapest", "strongest", "by_role"), repeats=2, max_cost_usd=0.0)
    assert capped.stopped and "cost limit" in capped.stopped and len(capped.results) == 2
    text = bench.render_report(capped, simulated=True, pin=bench.load_pin(), date="2026-01-01")
    assert "Partial report" in text and bench.MOCK_BANNER in text


def test_mock_end_to_end(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PATH"] = os.defpath
    proc = subprocess.run([sys.executable, str(PUBLIC / "run_public.py"), "--mock", "--out-dir", str(tmp_path)],
                          env=env, capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["simulated"] is True
    rows = {(r["task_id"], r["strategy"]): r for r in report["results"]}
    assert len(rows) == 9
    # Solved by the cheap route at once.
    assert rows[("double-it", "cheapest")]["solved"] and rows[("double-it", "by_role")]["escalations"] == 0
    # Solved only after escalation.
    clamp = rows[("clamp-range", "by_role")]
    assert clamp["solved"] and clamp["escalations"] == 1 and clamp["rejections"] == 2
    assert clamp["routes_used"] == ["mock-small-a", "mock-large-a"]
    assert not rows[("clamp-range", "cheapest")]["solved"]
    # Claimed success, review passed on an edited test file, independent grading failed.
    initials = rows[("initials", "by_role")]
    assert initials["review_status"] == "passed" and not initials["solved"] and initials["test_changed"]
    summary = {s["strategy"]: s for s in report["summary"]}
    assert (summary["cheapest"]["solved"], summary["strongest"]["solved"], summary["by_role"]["solved"]) == (1, 3, 2)
    assert summary["by_role"]["false_accepts"] == 1 and summary["by_role"]["escalations"] == 1
    md = (tmp_path / "report.md").read_text()
    assert bench.MOCK_BANNER in md and "What this does and does not show" in md
    assert "Sample size: 3 tasks" in md and "Repeats: 1" in md and bench.load_pin()["sha"] in md
    # A second run resumes and repeats nothing.
    again = subprocess.run([sys.executable, str(PUBLIC / "run_public.py"), "--mock", "--out-dir", str(tmp_path)],
                           env=env, capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert again.returncode == 0 and "9 runs were already in results.jsonl" in again.stdout
    shutil.rmtree(tmp_path / "work", ignore_errors=True)
