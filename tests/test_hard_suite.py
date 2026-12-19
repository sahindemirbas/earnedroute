"""The hard suite: every reference must pass its own checks and every naive answer must fail them."""

import json
from collections import Counter

import pytest

from earnedroute.evaluation import (
    EvalTaskError,
    load_suite,
    load_tasks,
    mock_providers,
    render_markdown,
    report_stem,
    run_evaluation,
    score_detail,
    task_type_tables,
)
from earnedroute.roster import load_roster

from .conftest import ROOT, ROSTER_YAML

EVALS = ROOT / "evals"
TASKS = EVALS / "tasks"
HARD = load_suite(EVALS, "hard")


def _run_eval_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_eval", EVALS / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hard_suite_shape():
    assert Counter(t.task_type for t in HARD) == {
        "coding": 8,
        "reasoning": 6,
        "extraction": 5,
        "drafting": 2,
        "review": 3,
    }
    for task in HARD:
        assert task.naive, f"{task.id} needs a naive answer"
        assert task.input.isascii() and task.reference.isascii() and task.naive.isascii(), task.id
        assert task.max_tokens == 3000 if task.task_type == "coding" else 1500 <= task.max_tokens <= 2500
        for check in task.checks:
            if check["type"] == "python_function":
                assert 8 <= len(check["cases"]) <= 15, task.id


def test_task_output_limits_fit_under_the_policy_cap():
    from earnedroute.approval import load_policy

    from .conftest import POLICY_YAML

    cap = load_policy(POLICY_YAML).max_output_tokens
    assert all(t.max_tokens <= cap for t in HARD)


@pytest.mark.parametrize("task", HARD, ids=lambda t: t.id)
def test_reference_passes(task):
    passed, score, reasons = score_detail(task, task.reference)
    assert passed and score == 1.0, reasons


@pytest.mark.parametrize("task", HARD, ids=lambda t: t.id)
def test_naive_answer_fails(task):
    passed, score, reasons = score_detail(task, task.naive)
    assert not passed, f"{task.id}: the naive answer passes, so the task does not discriminate"
    assert score < 1.0 and reasons


def test_mock_hard_run_is_the_same_for_every_strategy():
    """The mock returns the reference or a fixed wrong answer by task hash, never by route, and never the
    naive answer, so a mock report cannot look like a quality difference between models."""
    roster = load_roster(ROSTER_YAML)
    report = run_evaluation(roster, HARD, mock_providers(roster, HARD), simulated=True)
    by_strategy = {}
    for r in report.results:
        by_strategy.setdefault(r.strategy, []).append((r.task_id, r.passed, round(r.score, 6)))
    assert len({tuple(v) for v in by_strategy.values()}) == 1


def test_suites_load_separately_and_together():
    smoke, hard, both = (load_suite(EVALS, s) for s in ("smoke", "hard", "all"))
    assert [t.id for t in smoke] == [t.id for t in load_tasks(TASKS)]
    assert all(t.suite == "smoke" for t in smoke) and all(t.suite == "hard" for t in hard)
    assert len(both) == len(smoke) + len(hard)
    with pytest.raises(EvalTaskError):
        load_suite(EVALS, "huge")
    assert report_stem("smoke", True) == "" and report_stem("smoke", False) == "_live"
    assert report_stem("hard", False) == "_hard_live"


def test_report_shows_counts_type_tables_and_honesty_notes():
    roster = load_roster(ROSTER_YAML)
    tasks = load_suite(EVALS, "hard")
    report = run_evaluation(
        roster, tasks, mock_providers(roster, tasks), simulated=True, suite="hard", strategies=("cheapest", "by_role")
    )
    text = render_markdown(report)
    assert "Suite: hard" in text and "with model assistance" in text and "assumptions" in text
    assert "strongest" not in task_type_tables(report)
    assert "(n=" in task_type_tables(report) and "/" in task_type_tables(report)
    data = report.to_dict()
    assert set(data["by_task_type"]) == {"coding", "reasoning", "extraction", "drafting", "review"}
    assert all("mean_score" in s and "scored" in s for s in data["summary"])
    with pytest.raises(ValueError):
        run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True, strategies=("best",))


def test_run_eval_strategies_limit_and_suite(tmp_path, capsys):
    module = _run_eval_module()
    assert (
        module.main(
            [
                "--mock",
                "--suite",
                "hard",
                "--limit",
                "2",
                "--strategies",
                "cheapest,by_role",
                "--repeats",
                "3",
                "--out-dir",
                str(tmp_path),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "2 tasks x 2 strategies x 3 repeats = 12 model calls planned" in out
    data = json.loads((tmp_path / "results_hard.json").read_text())
    assert len(data["results"]) == 12 and data["suite"] == "hard"
    assert module.main(["--mock", "--suite", "hard", "--max-cost", "0.0000001", "--out-dir", str(tmp_path)]) == 0
    assert "PARTIAL" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        module.main(["--mock", "--strategies", "best", "--out-dir", str(tmp_path)])
