"""Reviewer-only files: in the reviewer's throwaway copy only, never in the worker's copy, never merged back."""

from __future__ import annotations

from pathlib import Path

import pytest

from earnedroute.memory import Memory
from earnedroute.planner import Job, JobError, Subtask, parse_job
from earnedroute.providers import MockScenario, final_turn, tool_turn
from earnedroute.receipts import ReceiptStore, path_digests, tree_hash
from earnedroute.workcopy import throwaway_copy

from .test_workspace_jobs import CALC, CHECK, CHECKING_REVIEW, GOOD_FIX, RUN_CHECK, WRONG_FIX, orchestrator

CRITERION = "`python3 check.py` exits 0"
# The worker writes its own check.py, which passes whatever calc.py does; the reviewer's copy replaces it.
OWN_CHECK = ("write_file", {"path": "check.py", "content": "raise SystemExit(0)\n"})


def scenarios(worker):
    review = MockScenario(review_script=CHECKING_REVIEW)
    return {"a-small": worker, "b-small": review, "b-large": review}


def job():
    sub = Subtask(
        "s0",
        "Make add() return the sum. The acceptance check is held by the reviewer.",
        "coding",
        done_criteria=(CRITERION,),
        reviewer_files={"check.py": CHECK},
    )
    return Job(name="hidden", goal="fix calc", subtasks=(sub,))


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    return root


def test_worker_cannot_see_the_file_and_the_reviewer_runs_it(two_family_roster, ws, tmp_path):
    worker = MockScenario(
        agent_script=(tool_turn(RUN_CHECK), tool_turn(GOOD_FIX), tool_turn(OWN_CHECK), final_turn("Fixed add()."))
    )
    with Memory(str(tmp_path / "r.db")) as memory:
        orch = orchestrator(two_family_roster, scenarios(worker), memory, tmp_path)
        result = orch.run(job(), workspace=ws, run_id="h1")
        res = result.subtasks[0]
        assert result.status == "completed" and res.review_status == "passed"
        assert res.checks and [c["state"] for c in res.checks] == ["passed"]
        final = Path(result.workspace)
        # Not merged back: the final tree keeps the worker's own check.py, the source folder has none.
        assert (final / "check.py").read_text() == "raise SystemExit(0)\n"
        assert not (ws / "check.py").exists()
        # The receipt hashes the worker's tree, so it is valid on the final files.
        assert res.checks[0]["tree_hash"] == tree_hash(final)
        assert [r["status"] for r in ReceiptStore(memory).verify("h1", final)] == ["valid"]
        assert result.evidence == "current"


def test_a_wrong_fix_fails_the_hidden_check_even_with_a_passing_worker_copy(two_family_roster, ws, tmp_path):
    worker = MockScenario(
        agent_script=(tool_turn(WRONG_FIX), tool_turn(OWN_CHECK), final_turn("Done.")),
        revision_script=(final_turn("Still done."),),
    )
    with Memory(str(tmp_path / "r.db")) as memory:
        orch = orchestrator(two_family_roster, scenarios(worker), memory, tmp_path)
        result = orch.run(job(), workspace=ws, run_id="h2")
        res = result.subtasks[0]
        assert res.checks and res.checks[0]["state"] == "failed"
        assert res.review_status != "passed"


def test_worker_copy_never_holds_the_file(two_family_roster, ws, tmp_path):
    worker = MockScenario(
        agent_script=(tool_turn(("read_file", {"path": "check.py"})), tool_turn(GOOD_FIX), final_turn("Fixed."))
    )
    with Memory(str(tmp_path / "r.db")) as memory:
        orch = orchestrator(two_family_roster, scenarios(worker), memory, tmp_path)
        result = orch.run(job(), workspace=ws, run_id="h3")
    assert not (Path(result.workspace) / "check.py").exists()
    assert result.subtasks[0].review_status == "passed"
    worker_calls = [c for c in orch.providers["mock"].calls if c.model == "a-small"]
    assert worker_calls and not any("add(2, 3) == 5" in str(c) for c in worker_calls)


def test_overlay_replaces_a_worker_file_and_the_hash_counts_the_worker_version(tmp_path):
    (tmp_path / "a.py").write_text("worker\n")
    (tmp_path / "t.py").write_text("worker test\n")
    files = {"t.py": "hidden test\n", "sub/u.py": "hidden u\n"}
    with throwaway_copy(tmp_path, overlay=files) as copy:
        assert (copy / "t.py").read_text() == "hidden test\n" and (copy / "sub" / "u.py").read_text() == "hidden u\n"
        assert tree_hash(copy) != tree_hash(tmp_path)
        assert tree_hash(copy, path_digests(tmp_path, files)) == tree_hash(tmp_path)
    assert (tmp_path / "t.py").read_text() == "worker test\n" and not (tmp_path / "sub").exists()


def test_job_file_reviewer_files(tmp_path):
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "t_test.py").write_text("def test_x():\n    pass\n")
    data = {
        "name": "j",
        "subtasks": [
            {
                "id": "s",
                "prompt": "p",
                "task_type": "coding",
                "reviewer_files": [
                    {"path": "hidden/t_test.py", "name": "t_test.py"},
                    {"name": "deep/x.txt", "content": "x"},
                ],
            }
        ],
    }
    sub = parse_job(data, base_dir=tmp_path).subtasks[0]
    assert sub.reviewer_files == {"t_test.py": "def test_x():\n    pass\n", "deep/x.txt": "x"}
    for bad in ("../escape.py", "/abs.py", ".git/config"):
        data["subtasks"][0]["reviewer_files"] = [{"name": bad, "content": "x"}]
        with pytest.raises(JobError, match="relative path inside the workspace"):
            parse_job(data, base_dir=tmp_path)
