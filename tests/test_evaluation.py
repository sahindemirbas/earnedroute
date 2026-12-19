import importlib.util
import json

import pytest

from earnedroute.evaluation import (
    EvalTaskError,
    SimulatedEvalProvider,
    json_from,
    load_tasks,
    mock_providers,
    planned_calls,
    render_markdown,
    run_check,
    run_check_scored,
    run_evaluation,
    run_python_function,
    score_output,
    select_route,
)
from earnedroute.providers import MockProvider
from earnedroute.providers.base import CompletionResponse
from earnedroute.roster import load_roster
from earnedroute.selection import RouteSelector

from .conftest import LIVE_ROSTER_YAML, ROOT, ROSTER_YAML

TASKS = ROOT / "evals" / "tasks"


def test_task_set_loads_and_every_reference_passes_its_checks():
    tasks = load_tasks(TASKS)
    assert sum(t.task_type == "coding" for t in tasks) >= 4
    for task in tasks:
        assert score_output(task, task.reference) == (True, []), task.id
        assert not score_output(task, "[simulated wrong answer]")[0], task.id


def test_allergen_task_states_how_traces_count():
    text = (TASKS / "ext_allergens.yaml").read_text()
    assert "may contain traces" in text and "do not include it" in text


def test_invalid_task_files_are_rejected(tmp_path):
    (tmp_path / "bad.yaml").write_text("id: x\ntask_type: extraction\ninput: hi\nreference: hi\nchecks: []\n")
    with pytest.raises(EvalTaskError, match="checks"):
        load_tasks(tmp_path)


@pytest.mark.parametrize(
    "check, output, passed",
    [
        ({"type": "contains_any", "expected": ["corrected", "revised"]}, "please issue a Corrected version", True),
        ({"type": "contains_any", "expected": ["corrected", "revised"]}, "please fix it", False),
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


def test_json_parsing_tolerates_code_fences_and_prose():
    assert json_from('```json\n{"a": 1}\n```') == {"a": 1}
    assert json_from('Here you go:\n```\n{"a": [1, 2]}\n```\nThanks.') == {"a": [1, 2]}
    assert json_from('Sure. {"a": 2} done') == {"a": 2}
    assert json_from("no json here") is None
    assert run_check({"type": "json_fields", "expected": {"total": 3}}, '```json\n{"total": 3}\n```')[0]


def test_python_function_check_runs_code_in_a_subprocess():
    cases = [[[2, 3], 5], [[0, 0], 0]]
    assert run_python_function("def add(a, b):\n    return a + b\n", "add", cases) == (True, "ok")
    ok, why = run_python_function("def add(a, b):\n    return a - b\n", "add", cases)
    assert not ok and "expected 5" in why
    ok, why = run_python_function("def add(a, b):\n    while True:\n        pass\n", "add", cases, timeout_s=1)
    assert not ok and "timed out" in why
    assert not run_python_function("this is not python", "add", cases)[0]
    fenced = "```python\ndef add(a, b):\n    return a + b\n```"
    assert run_check({"type": "python_function", "function": "add", "cases": cases}, fenced)[0]


def test_strategy_selection():
    roster = load_roster(ROSTER_YAML)
    sel = RouteSelector(roster, available_providers={"mock"})
    task = load_tasks(TASKS)[0]
    cheapest = select_route("cheapest", task, sel)
    strongest = select_route("strongest", task, sel)
    assert cheapest.tier == 1 and strongest.tier == max(r.tier for r in roster.routes if r.enabled)
    assert select_route("by_role", task, sel) == sel.choose(task.task_type)[0]


def test_simulation_is_deterministic_and_route_independent_in_rate():
    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)
    first = run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True)
    second = run_evaluation(roster, tasks, {"mock": SimulatedEvalProvider(tasks)}, simulated=True)
    assert [r.passed for r in first.results] == [r.passed for r in second.results]
    assert first.simulated and "SIMULATED" in render_markdown(first)


def test_repeats_cost_stop_and_raw_outputs(tmp_path):
    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)
    report = run_evaluation(
        roster, tasks, mock_providers(roster, tasks), simulated=True, repeats=2, output_dir=tmp_path
    )
    assert len(report.results) == planned_calls(tasks, repeats=2)
    assert all((tmp_path / r.output_file).exists() for r in report.results)
    capped = run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True, repeats=3, max_cost_usd=1e-9)
    assert capped.stopped and 0 < len(capped.results) < planned_calls(tasks, repeats=3)
    assert "Partial report" in render_markdown(capped)


def test_provider_error_is_recorded_not_raised():
    from earnedroute.providers.base import ProviderError

    class Broken(MockProvider):
        def complete(self, request):
            raise ProviderError("down", retryable=False)

    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)[:1]
    report = run_evaluation(roster, tasks, {"mock": Broken()}, simulated=True)
    assert all(not r.passed and "provider error" in r.reasons[0] for r in report.results)


def test_truncated_reply_is_recorded_not_scored():
    class CutOff(MockProvider):
        def complete(self, request):
            return CompletionResponse(
                text="```python\ndef f(",
                model=request.model,
                input_tokens=5,
                output_tokens=request.max_tokens,
                simulated=True,
                truncated=True,
            )

    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)[:2]
    report = run_evaluation(roster, tasks, {"mock": CutOff()}, simulated=True)
    assert all(r.truncated and not r.passed and "truncated at max_tokens" in r.reasons[0] for r in report.results)
    for summary in report.summaries():
        assert summary.truncated == summary.runs and summary.failed == 0 and summary.success_rate == 0.0
    text = render_markdown(report)
    assert "Truncated" in text and "(1 truncated)" in text
    assert report.to_dict()["summary"][0]["truncated"] == 2


def test_fixed_tasks_accept_the_answers_live_models_gave():
    by_id = {t.id: t for t in load_tasks(TASKS)}
    email = (
        "Dear Valfiore Dairy team, on invoice INV-VF-2041 the ricotta VF-RIC-1 is charged at 2.35 EUR "
        "instead of the agreed 2.10 EUR. Could you please issue a corrected version? Kind regards"
    )
    assert score_output(by_id["drf_dispute_email"], email)[0]
    assert not score_output(by_id["drf_dispute_email"], email.replace("issue a corrected version", "check it"))[0]
    sku = by_id["cod_parse_sku"]
    assert "Leading whitespace is ignored" in " ".join(sku.input.split())
    assert any(case[0] == ["  NM-0877 flour"] for case in sku.checks[0]["cases"])


def test_task_max_tokens_leave_room_for_reasoning_models():
    for task in load_tasks(TASKS):
        assert task.max_tokens >= (1500 if task.task_type == "coding" else 800), task.id


def _run_eval_module():
    spec = importlib.util.spec_from_file_location("run_eval", ROOT / "evals" / "run_eval.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_eval_script_mock(tmp_path, capsys):
    assert _run_eval_module().main(["--mock", "--out-dir", str(tmp_path), "--repeats", "2"]) == 0
    out = capsys.readouterr().out
    assert "model calls planned" in out and (tmp_path / "report.md").exists()
    data = json.loads((tmp_path / "results.json").read_text())
    assert data["simulated"] and data["repeats"] == 2


def test_run_eval_live_without_keys_fails_cleanly(tmp_path, monkeypatch, capsys):
    for var in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert _run_eval_module().main(["--roster", str(LIVE_ROSTER_YAML), "--out-dir", str(tmp_path)]) == 2


def test_committed_mock_report_is_current():
    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)
    report = run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True)
    assert (ROOT / "evals" / "report.md").read_text() == render_markdown(report)


def test_partial_scores_for_code_records_and_defects():
    cases = [[[1], 1], [[2], 2], [[3], 4], [[4], 8]]
    ok, _, score = run_check_scored(
        {"type": "python_function", "function": "f", "cases": cases}, "def f(x):\n    return x\n"
    )
    assert not ok and score == 0.5
    ok, _, score = run_check_scored(
        {"type": "python_function", "function": "f", "cases": [[[1], [1, 2]]]}, "def f(x):\n    return (1, 2)\n"
    )
    assert ok and score == 1.0  # tuples compare like the JSON lists in the cases
    rec = {
        "type": "json_records",
        "key": "lines",
        "match_on": "sku",
        "tolerance": 0.01,
        "expected": [{"sku": "A", "qty": 2, "tags": ["x", "y"]}, {"sku": "B", "qty": 1.5, "tags": []}],
    }
    out = '{"lines": [{"sku": "a", "qty": 2, "tags": ["Y", "x"]}, {"sku": "B", "qty": 1.505, "tags": []}]}'
    assert run_check_scored(rec, out)[0]
    ok, why, score = run_check_scored(rec, '{"lines": [{"sku": "A", "qty": 3, "tags": ["x", "y"]}, {"sku": "C"}]}')
    assert not ok and "missing record B" in why and score == 2 / 7
    dfx = {
        "type": "defects",
        "key": "defects",
        "field": "ref",
        "clean": [9],
        "expected": [{"refs": [3, 4], "keywords": ["round"]}, {"refs": [7]}],
    }
    out = '{"defects": [{"ref": "L4", "issue": "Rounding uses float"}, {"ref": 7, "issue": "x"}, {"ref": 1}]}'
    assert run_check_scored(dfx, out) == (True, "ok", 1.0)  # an extra finding costs nothing
    ok, why, score = run_check_scored(dfx, '{"defects": [{"ref": "L4", "issue": "typo"}, {"ref": "L9"}]}')
    assert not ok and "false alarm at 9" in why and score == 0.0


def test_new_check_types_and_tolerance():
    assert run_check({"type": "not_contains", "expected": ["margin"]}, "our MARGIN is")[0] is False
    assert run_check({"type": "min_words", "limit": 3}, "one two")[0] is False
    assert run_check({"type": "json_fields", "expected": {"a": 7.1}, "tolerance": 0.01}, '{"a": 7.105}')[0]
    assert not run_check({"type": "json_fields", "expected": {"a": 7.1}, "tolerance": 0.01}, '{"a": 7.12}')[0]


def test_mock_pass_pattern_is_the_same_for_every_route():
    roster = load_roster(ROSTER_YAML)
    tasks = load_tasks(TASKS)
    report = run_evaluation(roster, tasks, mock_providers(roster, tasks), simulated=True, repeats=2)
    patterns = {
        s: [(r.task_id, r.repeat, r.passed) for r in report.results if r.strategy == s]
        for s in ("cheapest", "strongest", "by_role")
    }
    assert patterns["cheapest"] == patterns["strongest"] == patterns["by_role"]
