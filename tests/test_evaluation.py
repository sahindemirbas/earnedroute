import json

import pytest

from earnedroute.evaluation import (
    MOCK_NOTICE,
    EvalReport,
    EvalTask,
    EvalTaskError,
    SimulatedEvalProvider,
    TaskResult,
    candidates,
    load_tasks,
    mock_providers,
    render_markdown,
    run_check,
    run_evaluation,
    run_task,
    score_output,
    select_chain,
    simulated_success_probability,
    write_report,
)
from earnedroute.providers import MockProvider, MockScenario
from earnedroute.router import Router

from .conftest import MODELS_YAML, ROOT, make_matrix, model

TASKS_DIR = ROOT / "evals" / "tasks"


def make_task(**over):
    base = dict(id="t", capability="extraction", difficulty="low", input="Extract it.",
                checks=({"type": "contains_all", "expected": ["ok"]},), reference="ok")
    base.update(over)
    return EvalTask(**base)


def test_task_set_loads_and_every_reference_passes_its_checks():
    tasks = load_tasks(TASKS_DIR)
    assert len(tasks) == 12
    assert {t.capability for t in tasks} == {"extraction", "reasoning", "drafting", "review"}
    for task in tasks:
        assert score_output(task, task.reference) == (True, []), task.id
        assert not score_output(task, "[simulated wrong answer]")[0], task.id


def test_invalid_task_files_are_rejected(tmp_path):
    (tmp_path / "bad.yaml").write_text("id: x\ncapability: extraction\ninput: hi\nreference: hi\nchecks: []\n")
    with pytest.raises(EvalTaskError, match="checks"):
        load_tasks(tmp_path)


@pytest.mark.parametrize(
    "check, output, passed",
    [
        ({"type": "json_fields", "expected": {"total": 412.8}}, '{"total": "412.80"}', True),
        ({"type": "json_fields", "expected": {"name": "Valfiore"}}, '{"name": "valfiore "}', True),
        ({"type": "json_fields", "expected": {"total": 1}}, "no json", False),
        ({"type": "flagged_items", "key": "f", "expected": ["A", "B"]}, '{"f": ["b", "a"]}', True),
        ({"type": "flagged_items", "key": "f", "expected": ["A"]}, '{"f": ["A", "B"]}', False),
        ({"type": "flagged_items", "key": "l", "field": "sku", "expected": ["X"]}, '{"l": [{"sku": "x"}]}', True),
        ({"type": "flagged_items", "key": "l", "field": "sku", "expected": ["X"]}, '{"l": ["x"]}', False),
        ({"type": "contains_all", "expected": ["VERDICT: FAIL"]}, "verdict: fail", True),
        ({"type": "max_words", "limit": 3}, "one two three four", False),
    ],
)
def test_checks(check, output, passed):
    assert run_check(check, output)[0] is passed


def test_strategy_selection():
    matrix = make_matrix(
        model("cheap", "alpha", 0.1, 0.4, extraction=0.65, reasoning=0.5),
        model("mid", "beta", 1.0, 4.0, extraction=0.8, reasoning=0.8),
        model("dear", "alpha", 5.0, 20.0, extraction=0.95, reasoning=0.95),
    )
    pool = candidates(matrix, ["mock"])
    router = Router(matrix, available_providers=["mock"])
    easy = make_task(difficulty="low")
    hard = make_task(capability="reasoning", difficulty="high")
    assert [m.name for m in select_chain("most_expensive", hard, router, pool)] == ["dear"]
    assert [m.name for m in select_chain("cheapest", hard, router, pool)] == ["cheap"]
    assert select_chain("routed", easy, router, pool)[0].name == "cheap"
    assert select_chain("routed", hard, router, pool)[0].name == "dear"
    assert select_chain("routed", make_task(capability="drafting"), router, pool) == []
    assert select_chain("cheapest", easy, router, []) == []
    with pytest.raises(ValueError):
        select_chain("random", easy, router, pool)


def test_routed_strategy_fails_over_on_provider_error():
    matrix = make_matrix(model("first", "alpha", 0.1, 0.1, extraction=0.9),
                         model("second", "beta", 1.0, 1.0, extraction=0.9))
    task = make_task(reference="whatever")
    provider = MockProvider({"first": MockScenario(error_times=1)})
    result = run_task(task, "routed", list(matrix.models), {"mock": provider})
    assert result.attempts == 2 and result.model == "second"
    assert "provider error" in result.reasons[0]


def test_simulation_is_deterministic_and_follows_score_margin():
    assert simulated_success_probability(0.95, "low") > simulated_success_probability(0.6, "high")
    assert 0.05 <= simulated_success_probability(0.0, "high") <= simulated_success_probability(1.0, "low") <= 0.95
    tasks = load_tasks(TASKS_DIR)
    from earnedroute.matrix import load_matrix

    matrix = load_matrix(MODELS_YAML)
    first = run_evaluation(matrix, tasks, mock_providers(matrix, tasks), simulated=True)
    second = run_evaluation(matrix, tasks, {"mock": SimulatedEvalProvider(matrix, tasks)}, simulated=True)
    assert [(r.model, r.passed, r.cost_usd) for r in first.results] == [
        (r.model, r.passed, r.cost_usd) for r in second.results
    ]
    assert {s.strategy for s in first.summaries()} == {"most_expensive", "cheapest", "routed"}
    assert all(r.model.startswith("mock-") for r in first.results)


def test_summary_and_report_generation(tmp_path):
    tasks = [make_task(id="a"), make_task(id="b")]
    results = [
        TaskResult("a", "cheapest", "m1", True, 0.001, 100.0, 1),
        TaskResult("b", "cheapest", "m1", False, 0.002, 300.0, 1, ["contains_all: missing"]),
    ]
    report = EvalReport("mock", True, tasks, results)
    (summary,) = report.summaries()
    assert summary.success_rate == 0.5
    assert summary.cost_usd == pytest.approx(0.003)
    text = render_markdown(report)
    assert text.startswith("# Evaluation report (mock mode, simulated)")
    assert MOCK_NOTICE in text and "Live results are pending" in text
    assert "| a | extraction | low | m1 pass |" in text
    md, js = write_report(report, tmp_path)
    data = json.loads(js.read_text())
    assert data["simulated"] is True and data["summary"][0]["success_rate"] == 0.5
    assert md.read_text() == text


def test_run_eval_script_mock(tmp_path, capsys):
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_eval", ROOT / "evals" / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["--mock", "--out-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "SIMULATED:" in out and "routed" in out
    assert (tmp_path / "report.md").exists() and (tmp_path / "results.json").exists()


def test_committed_mock_report_is_current(tmp_path):
    from earnedroute.matrix import load_matrix

    tasks = load_tasks(TASKS_DIR)
    matrix = load_matrix(MODELS_YAML)
    report = run_evaluation(matrix, tasks, mock_providers(matrix, tasks), simulated=True)
    assert (ROOT / "evals" / "report.md").read_text() == render_markdown(report), (
        "regenerate with: python evals/run_eval.py --mock"
    )
