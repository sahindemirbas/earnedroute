import importlib.util

from .conftest import ROOT


def test_readme_output_blocks_match_real_runs():
    spec = importlib.util.spec_from_file_location("update_readme", ROOT / "scripts" / "update_readme.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    current = (ROOT / "README.md").read_text(encoding="utf-8")
    assert module.render(current) == current, "run: python scripts/update_readme.py"
