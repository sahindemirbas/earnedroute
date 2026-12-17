import pytest

from earnedroute.providers import MockProvider, MockScenario
from earnedroute.providers.base import AuthError, CompletionRequest, Provider, ProviderError
from earnedroute.resilience import AllModelsFailed, RateLimiter, ResilientCaller, RetryPolicy

from .conftest import make_roster, route


class FailingProvider(Provider):
    name = "mock"

    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        raise self.exc


def chain():
    m = make_roster(route("first", "alpha", 1, 1, 1, ["review"]), route("second", "beta", 1, 2, 2, ["review"]))
    return [m.get("first"), m.get("second")]


def build(spec):
    return CompletionRequest(model=spec.model_id, prompt="hello")


def test_retry_backoff_without_real_sleep():
    sleeps = []
    provider = MockProvider({"first": MockScenario(timeout_times=2)})
    caller = ResilientCaller({"mock": provider}, RetryPolicy(max_attempts=3, base_delay_s=0.5),
                             sleep=sleeps.append)
    outcome = caller.call(chain(), build)
    assert outcome.route.name == "first"
    assert sleeps == [0.5, 1.0]
    assert [a.outcome for a in outcome.attempts] == ["timeout", "timeout", "ok"]


def test_failover_after_rate_limit_exhausts_retries():
    sleeps = []
    provider = MockProvider({"first": MockScenario(rate_limit_times=10, retry_after=2.0)})
    caller = ResilientCaller({"mock": provider}, RetryPolicy(max_attempts=3), sleep=sleeps.append)
    outcome = caller.call(chain(), build)
    assert outcome.route.name == "second"
    assert sleeps == [2.0, 2.0]  # Retry-After honoured, then failover
    assert [a.outcome for a in outcome.attempts] == ["rate_limited"] * 3 + ["ok"]


def test_long_retry_after_fails_over_immediately():
    sleeps = []
    provider = MockProvider({"first": MockScenario(rate_limit_times=1, retry_after=120.0)})
    caller = ResilientCaller({"mock": provider}, RetryPolicy(max_delay_s=8.0), sleep=sleeps.append)
    assert caller.call(chain(), build).route.name == "second"
    assert sleeps == []


def test_failover_after_non_retryable_provider_error():
    sleeps = []
    failing = FailingProvider(ProviderError("bad request", status_code=400))
    caller = ResilientCaller({"mock": failing}, sleep=sleeps.append)
    with pytest.raises(AllModelsFailed) as info:
        caller.call(chain(), build)
    assert failing.calls == 2  # one try per model, no retries
    assert sleeps == []
    assert [a.model for a in info.value.attempts] == ["first", "second"]


def test_auth_error_is_not_retried():
    caller = ResilientCaller({"mock": FailingProvider(AuthError("no key"))}, sleep=lambda s: None)
    with pytest.raises(AllModelsFailed) as info:
        caller.call(chain(), build)
    assert [a.outcome for a in info.value.attempts] == ["auth_error", "auth_error"]


def test_missing_provider_fails_over():
    m = make_roster(route("live", "x", 1, 1, 1, ["review"], provider="openai"),
                    route("mocky", "y", 1, 1, 1, ["review"]))
    caller = ResilientCaller({"mock": MockProvider()}, sleep=lambda s: None)
    outcome = caller.call([m.get("live"), m.get("mocky")], build)
    assert outcome.route.name == "mocky"
    assert outcome.attempts[0].outcome == "unavailable"


def test_backoff_is_capped():
    policy = RetryPolicy(max_attempts=10, base_delay_s=1.0, multiplier=3.0, max_delay_s=5.0)
    assert [policy.backoff(n) for n in (1, 2, 3)] == [1.0, 3.0, 5.0]
    assert policy.delay_for(10) is None


def test_rate_limiter_paces_with_fake_clock():
    now = [100.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    limiter = RateLimiter(2.0, clock=lambda: now[0], sleep=sleep)
    assert limiter.acquire() == 0.0
    now[0] += 0.5
    assert limiter.acquire() == pytest.approx(1.5)
    assert sleeps == [pytest.approx(1.5)]
