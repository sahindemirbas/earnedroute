import pytest

from earnedroute.router import NO_CAPABLE_MODEL, OVER_BUDGET, NoRouteError, Router, threshold_for

from .conftest import make_matrix, model


def test_cheapest_capable_model_first(two_family_matrix):
    router = Router(two_family_matrix)
    chain = router.route("extraction", "low")
    assert [m.name for m in chain] == ["a-small", "b-small", "b-large", "a-large"]


def test_difficulty_filters_out_weak_models(two_family_matrix):
    chain = Router(two_family_matrix).route("reasoning", "medium")
    assert [m.name for m in chain] == ["b-large", "a-large"]
    assert Router(two_family_matrix).route("reasoning", 0.89)[0].name == "a-large"


def test_budget_aware_routing_skips_unaffordable(two_family_matrix):
    router = Router(two_family_matrix)
    # 1000 in + 500 out: a-large costs 0.009, b-large 0.0075
    chain = router.route("reasoning", "medium", remaining_budget=0.008,
                         est_input_tokens=1000, est_output_tokens=500)
    assert [m.name for m in chain] == ["b-large"]


def test_over_budget_reason(two_family_matrix):
    with pytest.raises(NoRouteError) as info:
        Router(two_family_matrix).route("reasoning", "high", remaining_budget=0.0001)
    assert info.value.reason == OVER_BUDGET


def test_no_capable_model_reason(two_family_matrix):
    with pytest.raises(NoRouteError) as info:
        Router(two_family_matrix).route("reasoning", 0.99)
    assert info.value.reason == NO_CAPABLE_MODEL


def test_unavailable_provider_and_disabled_models_are_skipped():
    disabled = dict(model("cheap", "f", 0.0, 0.0, extraction=0.9), enabled=False)
    live = dict(model("live", "g", 0.1, 0.1, extraction=0.9), provider="openai")
    matrix = make_matrix(disabled, live, model("mocky", "h", 1, 1, extraction=0.9))
    chain = Router(matrix, available_providers={"mock"}).route("extraction", "low")
    assert [m.name for m in chain] == ["mocky"]


def test_threshold_for_validation():
    assert threshold_for("high") == 0.85
    assert threshold_for(0.3) == 0.3
    for bad in ("extreme", 1.5, True, None):
        with pytest.raises(ValueError):
            threshold_for(bad)
