import pytest

from earnedroute.matrix import MatrixError, load_matrix, parse_matrix

from .conftest import CAPS, MODELS_YAML, model


def test_shipped_matrix_loads_with_two_mock_families():
    matrix = load_matrix(MODELS_YAML)
    mock = [m for m in matrix.models if m.provider == "mock"]
    assert {m.family for m in mock} == {"mock-alpha", "mock-beta"}
    assert all(m.name.startswith("mock-") for m in mock)
    live = [m for m in matrix.models if m.provider != "mock"]
    assert live and all(not m.price_verified for m in live if m.provider != "ollama")


def _err(data):
    with pytest.raises(MatrixError) as info:
        parse_matrix(data)
    return str(info.value)


def test_missing_sections():
    assert "capabilities" in _err({"models": [model("x", "f", 1, 1, review=0.5)]})
    assert "models" in _err({"capabilities": CAPS})
    assert "mapping" in _err(["not", "a", "mapping"])


def test_duplicate_name_and_unknown_provider():
    a = model("x", "f", 1, 1, review=0.5)
    b = dict(model("x", "g", 1, 1, review=0.5), provider="nope")
    msg = _err({"capabilities": CAPS, "models": [a, b]})
    assert "duplicate name" in msg
    assert "unknown provider 'nope'" in msg


def test_score_range_and_unknown_capability():
    bad = model("x", "f", 1, 1, review=1.5)
    bad["scores"]["poetry"] = 0.5
    msg = _err({"capabilities": CAPS, "models": [bad]})
    assert "between 0 and 1" in msg
    assert "unknown capability 'poetry'" in msg


def test_negative_price_and_missing_family():
    bad = model("x", "", -1, 1, review=0.5)
    msg = _err({"capabilities": CAPS, "models": [bad]})
    assert "pricing.input_per_mtok" in msg
    assert "missing 'family'" in msg


def test_placeholder_model_id_must_be_disabled():
    entry = dict(model("x", "f", 1, 1, review=0.5), model_id="SET-ME")
    assert "SET-ME" in _err({"capabilities": CAPS, "models": [entry]})
    entry["enabled"] = False
    assert parse_matrix({"capabilities": CAPS, "models": [entry]}).get("x").enabled is False


def test_estimate_cost():
    m = parse_matrix({"capabilities": CAPS, "models": [model("x", "f", 2.0, 10.0, review=0.5)]}).get("x")
    assert m.estimate_cost(1_000_000, 0) == pytest.approx(2.0)
    assert m.estimate_cost(500, 100) == pytest.approx((500 * 2 + 100 * 10) / 1e6)
