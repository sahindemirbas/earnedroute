import importlib.util

from .conftest import ROOT


def test_readme_output_blocks_match_real_runs():
    spec = importlib.util.spec_from_file_location("update_readme", ROOT / "scripts" / "update_readme.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module.FILES) == 3 and sorted(n for v in module.FILES.values() for n in v) == sorted(module.BLOCKS)
    for rel, names in module.FILES.items():
        current = (ROOT / rel).read_text(encoding="utf-8")
        assert module.render(current, names, rel) == current, f"{rel}: run python scripts/update_readme.py"


def test_goal_run_block_shows_orchestrator_assignment():
    spec = importlib.util.spec_from_file_location("update_readme_goal", ROOT / "scripts" / "update_readme.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = module.goal_run()
    assert "Plan: assigned by orchestrator" in out
    assert "by orchestrator:" in out
    assert "simulated" in out
