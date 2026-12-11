from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from pydantic import BaseModel, SecretStr

from core.config import WorkerSettings
from llm.base import LLMRequest, LLMResponse, LLMUsage
from llm.errors import (
    BudgetExceededError,
    PermanentProviderError,
    RateLimitExceededError,
    StructuredOutputError,
    TransientProviderError,
)
from llm.rate_limit import InMemoryDailyQuotaStore, pacific_date_key
from llm.router import LLMRouter


class DummySchema(BaseModel):
    answer: str


class FakeProvider:
    """Deterministic fake LLMProvider scripted with responses or exceptions."""

    def __init__(self, outcomes: list[LLMResponse | BaseException]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.calls.append(request)
        if not self._outcomes:
            raise AssertionError("FakeProvider received more calls than scripted")
        next_item = self._outcomes.pop(0)
        if isinstance(next_item, BaseException):
            raise next_item
        return next_item


class SlowProvider:
    """Fake provider that sleeps longer than timeout to test router timeout enforcement."""

    def __init__(self, sleep_seconds: float) -> None:
        self._sleep_seconds = sleep_seconds
        self.call_count = 0

    async def generate(self, _request: LLMRequest) -> LLMResponse:
        self.call_count += 1
        await asyncio.sleep(self._sleep_seconds)
        return _make_response()


def _make_settings(
    *,
    fallback_enabled: bool = False,
    task_budget: int = 30000,
    timeout_seconds: float = 60.0,
    primary_rpm: int = 5,
    primary_rpd: int = 20,
    primary_tpm: int = 250000,
    max_wait_seconds: float = 65.0,
    max_retries: int = 2,
    primary_in_price: float | None = None,
    primary_out_price: float | None = None,
    fallback_in_price: float | None = None,
    fallback_out_price: float | None = None,
) -> WorkerSettings:
    return WorkerSettings(
        GEMINI_API_KEY=SecretStr("super-secret-gemini-key"),
        GROQ_API_KEY=SecretStr("super-secret-groq-key") if fallback_enabled else None,
        LLM_PRIMARY_PROVIDER="gemini",
        LLM_PRIMARY_MODEL="gemini-configured",
        LLM_PRIMARY_RPM=primary_rpm,
        LLM_PRIMARY_RPD=primary_rpd,
        LLM_PRIMARY_TPM=primary_tpm,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="groq-configured",
        LLM_FALLBACK_ENABLED=fallback_enabled,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        TASK_TOKEN_BUDGET=task_budget,
        LLM_REQUEST_TIMEOUT_SECONDS=timeout_seconds,
        LLM_RATE_LIMIT_MAX_WAIT_SECONDS=max_wait_seconds,
        LLM_MAX_TRANSIENT_RETRIES=max_retries,
        LLM_PRIMARY_INPUT_PRICE_PER_MILLION=primary_in_price,
        LLM_PRIMARY_OUTPUT_PRICE_PER_MILLION=primary_out_price,
        LLM_FALLBACK_INPUT_PRICE_PER_MILLION=fallback_in_price,
        LLM_FALLBACK_OUTPUT_PRICE_PER_MILLION=fallback_out_price,
    )


def _make_request(
    *,
    task_id: str = "task-1",
    max_output_tokens: int | None = 500,
    user_message: str = "Investigate issue #123",
    response_schema: type[BaseModel] | None = None,
) -> LLMRequest:
    return LLMRequest(
        task_id=task_id,
        run_id="run-1",
        node="investigate",
        system_message="CONFIDENTIAL_SYSTEM_PROMPT",
        user_message=user_message,
        response_schema=response_schema,
        max_output_tokens=max_output_tokens,
        temperature=0.0,
    )


def _make_response(
    *,
    provider: str = "gemini",
    model: str = "gemini-configured",
    input_tokens: int = 100,
    output_tokens: int = 50,
) -> LLMResponse:
    return LLMResponse(
        text="ok",
        parsed=None,
        usage=LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
        latency_ms=12.3,
        provider=provider,
        model=model,
        finish_reason="STOP",
    )


def _make_clock_and_sleep() -> tuple[
    Callable[[], float],
    Callable[[float], Any],
    list[float],
]:
    now = [1000.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    return clock, fake_sleep, sleeps


@pytest.mark.asyncio
async def test_transient_retry_with_full_jitter_backoff_and_retry_after() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    jitter_calls: list[tuple[float, float]] = []

    def deterministic_rand(low: float, high: float) -> float:
        jitter_calls.append((low, high))
        return high * 0.5

    primary = FakeProvider(
        [
            TransientProviderError("gemini", "gemini-configured", "rate limit", retry_after=3.5),
            TransientProviderError("gemini", "gemini-configured", "server busy", status_code=503),
            _make_response(),
        ]
    )
    router = LLMRouter(
        _make_settings(max_retries=2),
        primary_provider=primary,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
        rand_fn=deterministic_rand,
        backoff_base_seconds=1.0,
        backoff_max_seconds=10.0,
    )

    with structlog.testing.capture_logs() as logs:
        res = await router.generate(_make_request())

    assert res.text == "ok"
    assert len(primary.calls) == 3
    # Attempt 0: cap=1.0, jittered=0.5, retry_after=3.5 -> max(0.5, 3.5) = 3.5
    # Attempt 1: cap=2.0, jittered=1.0, retry_after=None -> 1.0
    assert jitter_calls == [(0.0, 1.0), (0.0, 2.0)]
    assert sleeps == [3.5, 1.0]
    usage_logs = [entry for entry in logs if entry.get("event") == "llm_usage"]
    assert len(usage_logs) == 1
    assert usage_logs[0]["retries"] == 2
    assert usage_logs[0]["fallback_used"] is False


@pytest.mark.asyncio
async def test_permanent_error_never_retries_and_never_falls_back() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider(
        [
            PermanentProviderError(
                "gemini",
                "gemini-configured",
                "invalid api key",
                category="auth",
                status_code=401,
            ),
        ]
    )
    fallback = FakeProvider([_make_response(provider="groq", model="groq-configured")])
    router = LLMRouter(
        _make_settings(fallback_enabled=True),
        primary_provider=primary,
        fallback_provider=fallback,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    with pytest.raises(PermanentProviderError):
        await router.generate(_make_request())

    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0
    assert sleeps == []


@pytest.mark.asyncio
async def test_budget_exceeded_before_call_and_after_accumulation() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    primary = FakeProvider(
        [
            _make_response(input_tokens=400, output_tokens=300),
            _make_response(input_tokens=100, output_tokens=50),
        ]
    )
    fallback = FakeProvider([_make_response(provider="groq", model="groq-configured")])
    router = LLMRouter(
        _make_settings(fallback_enabled=True, task_budget=1000),
        primary_provider=primary,
        fallback_provider=fallback,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    # First call: ~12 est input + 500 max_output = 512 <= 1000 -> succeeds, records 700 actual
    await router.generate(_make_request(task_id="t-budget", max_output_tokens=500))
    assert router.budget.used_tokens("t-budget") == 700

    # Second call: 700 + (~12 + 400) = 1112 > 1000 -> refused before provider, no fallback
    with pytest.raises(BudgetExceededError) as exc_info:
        await router.generate(_make_request(task_id="t-budget", max_output_tokens=400))

    assert exc_info.value.used_tokens == 700
    assert exc_info.value.budget == 1000
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0


@pytest.mark.asyncio
async def test_rpd_exhausted_refuses_call_without_invoking_provider() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    today_la = pacific_date_key()
    quota_store = InMemoryDailyQuotaStore({("gemini", today_la): 20})
    primary = FakeProvider([_make_response()])
    router = LLMRouter(
        _make_settings(primary_rpd=20),
        primary_provider=primary,
        daily_quota_store=quota_store,
        sleep=fake_sleep,
        clock=clock,
    )

    with pytest.raises(RateLimitExceededError) as exc_info:
        await router.generate(_make_request())

    assert exc_info.value.limit_kind == "rpd_exhausted"
    assert len(primary.calls) == 0


@pytest.mark.asyncio
async def test_rpm_sliding_window_waits_and_raises_when_over_max_wait() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider([_make_response(), _make_response(), _make_response()])
    router = LLMRouter(
        _make_settings(primary_rpm=1, max_wait_seconds=70.0),
        primary_provider=primary,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    await router.generate(_make_request(task_id="t1"))
    # Second immediate call hits RPM=1 -> waits 60s
    await router.generate(_make_request(task_id="t2"))
    assert sleeps == [60.0]

    # Router with short max_wait rejects instead of waiting 60s
    router_short = LLMRouter(
        _make_settings(primary_rpm=1, max_wait_seconds=5.0),
        primary_provider=FakeProvider([_make_response(), _make_response()]),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )
    await router_short.generate(_make_request(task_id="t3"))
    with pytest.raises(RateLimitExceededError) as exc_info:
        await router_short.generate(_make_request(task_id="t4"))
    assert exc_info.value.limit_kind == "rpm_window"


@pytest.mark.asyncio
async def test_fallback_disabled_by_default_and_enabled_after_transient_retries() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    transient = TransientProviderError("gemini", "gemini-configured", "down", status_code=503)

    # Disabled by default -> raises after retries without calling fallback
    primary_1 = FakeProvider([transient, transient, transient])
    fallback_1 = FakeProvider([_make_response(provider="groq", model="groq-configured")])
    router_disabled = LLMRouter(
        _make_settings(fallback_enabled=False, max_retries=2),
        primary_provider=primary_1,
        fallback_provider=fallback_1,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
        rand_fn=lambda _a, b: b,
    )
    with pytest.raises(TransientProviderError):
        await router_disabled.generate(_make_request())
    assert len(primary_1.calls) == 3
    assert len(fallback_1.calls) == 0

    # Enabled -> uses fallback after transient retries exhaust
    primary_2 = FakeProvider([transient, transient, transient])
    fallback_2 = FakeProvider(
        [
            _make_response(
                provider="groq",
                model="groq-configured",
                input_tokens=80,
                output_tokens=40,
            ),
        ]
    )
    router_enabled = LLMRouter(
        _make_settings(
            fallback_enabled=True,
            max_retries=2,
            fallback_in_price=0.5,
            fallback_out_price=1.5,
        ),
        primary_provider=primary_2,
        fallback_provider=fallback_2,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
        rand_fn=lambda _a, b: b,
    )

    with structlog.testing.capture_logs() as logs:
        res = await router_enabled.generate(_make_request())

    assert res.provider == "groq"
    assert len(primary_2.calls) == 3
    assert len(fallback_2.calls) == 1
    assert sleeps

    usage = [entry for entry in logs if entry.get("event") == "llm_usage"][-1]
    assert usage["fallback_used"] is True
    assert usage["provider"] == "groq"
    assert usage["model"] == "groq-configured"
    assert usage["input_tokens"] == 80
    assert usage["output_tokens"] == 40
    assert usage["estimated_cost"] == round((80 / 1e6) * 0.5 + (40 / 1e6) * 1.5, 8)


@pytest.mark.asyncio
async def test_structured_output_retries_at_most_once_and_counts_budget() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    bad_usage = LLMUsage(input_tokens=60, output_tokens=20, total_tokens=80)
    err = StructuredOutputError("gemini", "gemini-configured", "bad schema", usage=bad_usage)

    # Succeeds on 1 retry; no fallback triggered; both attempts counted in budget
    primary_ok = FakeProvider(
        [
            err,
            _make_response(input_tokens=60, output_tokens=30),
        ]
    )
    router_ok = LLMRouter(
        _make_settings(fallback_enabled=True, task_budget=5000),
        primary_provider=primary_ok,
        fallback_provider=FakeProvider([_make_response(provider="groq", model="groq-configured")]),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )
    with structlog.testing.capture_logs() as logs:
        await router_ok.generate(_make_request(task_id="t-struct", response_schema=DummySchema))

    assert len(primary_ok.calls) == 2
    assert router_ok.budget.used_tokens("t-struct") == 170  # 80 + 90
    usage = [entry for entry in logs if entry.get("event") == "llm_usage"][0]
    assert usage["retries"] == 1
    assert usage["input_tokens"] == 120
    assert usage["output_tokens"] == 50

    # Fails twice -> raises StructuredOutputError after max 1 retry, never falls back
    primary_fail = FakeProvider([err, err])
    fallback_unused = FakeProvider([_make_response(provider="groq", model="groq-configured")])
    router_fail = LLMRouter(
        _make_settings(fallback_enabled=True, task_budget=5000),
        primary_provider=primary_fail,
        fallback_provider=fallback_unused,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )
    with pytest.raises(StructuredOutputError):
        await router_fail.generate(_make_request(task_id="t-fail", response_schema=DummySchema))
    assert len(primary_fail.calls) == 2
    assert len(fallback_unused.calls) == 0


@pytest.mark.asyncio
async def test_usage_log_fields_cost_null_when_unset_and_no_secrets_logged() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    router = LLMRouter(
        _make_settings(primary_in_price=None, primary_out_price=None),
        primary_provider=FakeProvider([_make_response(input_tokens=200, output_tokens=100)]),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    with structlog.testing.capture_logs() as logs:
        await router.generate(_make_request(user_message="SECRET_USER_PROMPT_TEXT"))

    usage_logs = [entry for entry in logs if entry.get("event") == "llm_usage"]
    assert len(usage_logs) == 1
    entry = usage_logs[0]
    for field in (
        "task_id",
        "run_id",
        "node",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "retries",
        "estimated_cost",
        "fallback_used",
    ):
        assert field in entry
    assert entry["estimated_cost"] is None
    assert entry["fallback_used"] is False

    serialized = repr(logs)
    assert "CONFIDENTIAL_SYSTEM_PROMPT" not in serialized
    assert "SECRET_USER_PROMPT_TEXT" not in serialized
    assert "super-secret-gemini-key" not in serialized


@pytest.mark.asyncio
async def test_router_enforces_request_timeout() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    slow = SlowProvider(sleep_seconds=0.5)
    router = LLMRouter(
        _make_settings(timeout_seconds=0.05, max_retries=0),
        primary_provider=slow,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    with pytest.raises(TransientProviderError) as exc_info:
        await router.generate(_make_request())
    assert exc_info.value.status_code == 504
    assert slow.call_count == 1


@pytest.mark.asyncio
async def test_redis_daily_quota_store_uses_pacific_date_key() -> None:
    from llm.rate_limit import RedisDailyQuotaStore

    # 2026-12-12T06:30:00Z is 2026-12-11T22:30:00-08:00 in America/Los_Angeles
    utc_dt = datetime(2026, 12, 12, 6, 30, 0, tzinfo=UTC)
    day_key = pacific_date_key(utc_dt)
    assert day_key == "2026-12-11"

    redis_mock = MagicMock()
    redis_mock.eval = AsyncMock(side_effect=[1, 0])
    store = RedisDailyQuotaStore(redis_mock)

    assert await store.reserve("gemini", day_key, 20) is True
    assert await store.reserve("gemini", day_key, 20) is False
    assert redis_mock.eval.call_args_list[0].args[2] == "llm:rpd:gemini:2026-12-11"


@pytest.mark.asyncio
async def test_router_never_instantiates_or_calls_groq_when_fallback_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm.groq import GroqProvider
    from llm.router import create_router

    init_calls = 0
    original_init = GroqProvider.__init__

    def tracked_init(self: GroqProvider, *args: Any, **kwargs: Any) -> None:
        nonlocal init_calls
        init_calls += 1
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(GroqProvider, "__init__", tracked_init)

    transient = TransientProviderError("gemini", "gemini-configured", "down", status_code=503)
    primary = FakeProvider([transient, transient, transient])

    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    settings = _make_settings(fallback_enabled=False, max_retries=2)
    router = create_router(
        settings,
        daily_quota_store=InMemoryDailyQuotaStore(),
        primary_provider=primary,
        sleep=fake_sleep,
        clock=clock,
    )

    assert router.fallback_provider is None
    assert init_calls == 0

    with pytest.raises(TransientProviderError):
        await router.generate(_make_request())

    assert init_calls == 0
    assert len(primary.calls) == 3
