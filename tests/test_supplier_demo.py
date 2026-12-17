import importlib.util
import json
import sys

import pytest

from .conftest import ROOT

DEMO = ROOT / "examples" / "supplier_review"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"supplier_{name}", DEMO / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def demo():
    return _load("run_demo")


def _documents():
    docs = [("price_list.csv", (DEMO / "data" / "price_list.csv").read_text())]
    for folder in ("invoices", "delivery_notes"):
        for path in sorted((DEMO / "data" / folder).iterdir()):
            docs.append((f"{folder}/{path.name}", path.read_text()))
    return docs


def test_checks_find_exactly_the_planted_anomalies():
    checks = _load("checks")
    found = {(f.kind, f.invoice, f.sku) for f in checks.check_documents(_documents())}
    assert found == {
        ("price_above_list", "INV-VF-2041", "VF-RIC-1"),
        ("quantity_mismatch", "INV-VF-2041", "VF-BUT-1"),
        ("duplicate_invoice", "INV-NM-0877", None),
        ("missing_lot", "INV-NM-0877", "NM-FLR-25"),
        ("missing_allergen_info", "INV-VF-2043", "VF-MOZ-1"),
    }


def test_price_tolerance_suppresses_small_differences():
    checks = _load("checks")
    kinds = [f.kind for f in checks.check_documents(_documents(), price_tolerance_pct=15)]
    assert "price_above_list" not in kinds


def test_demo_runs_end_to_end_and_queues_after_approval(demo, tmp_path, capsys):
    code = demo.main(["--mock", "--yes", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "Deterministic findings (5)" in out
    assert "tool:supplier_checks" in out
    assert "Outbound step approved" in out
    drafts = list((tmp_path / "outbox").glob("supplier_emails_*.md"))
    assert len(drafts) == 1
    assert drafts[0].read_text().startswith("DRAFT ONLY, NOT SENT.")
    assert len(json.loads((tmp_path / "findings.json").read_text())) == 5


def test_demo_denied_outbound_step_writes_nothing(demo, tmp_path, capsys):
    code = demo.main(["--mock", "--no-approve", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 3
    assert "Outbound step not executed (status: rejected)" in out
    assert not (tmp_path / "outbox").exists()
