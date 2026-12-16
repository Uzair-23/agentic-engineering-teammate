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
from llm.base import LLMRequest, LLMResponse, LLMUsage, ReasoningEffort
from llm.errors import (
    BudgetExceededError,
    PermanentProviderError,
    RateLimitExceededError,
    RequestTooLargeError,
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
    primary_rpm: int = 30,
    primary_rpd: int = 1000,
    primary_tpm: int = 8000,
    primary_tpd: int = 200000,
    primary_max_completion: int = 2000,
    max_request_tokens: int = 6000,
    max_wait_seconds: float = 65.0,
    max_retries: int = 2,
    primary_in_price: float | None = None,
    primary_out_price: float | None = None,
    fallback_in_price: float | None = None,
    fallback_out_price: float | None = None,
) -> WorkerSettings:
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("super-secret-groq-key"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=primary_rpm,
        LLM_PRIMARY_RPD=primary_rpd,
        LLM_PRIMARY_TPM=primary_tpm,
        LLM_PRIMARY_TPD=primary_tpd,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=primary_max_completion,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-20b",
        LLM_FALLBACK_ENABLED=fallback_enabled,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=2000,
        LLM_MAX_REQUEST_TOKENS=max_request_tokens,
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
    reasoning_effort: ReasoningEffort = "medium",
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
        reasoning_effort=reasoning_effort,
    )


def _make_response(
    *,
    provider: str = "groq",
    model: str = "openai/gpt-oss-120b",
    input_tokens: int = 100,
    output_tokens: int = 50,
    reasoning_tokens: int = 20,
    rate_limit_headers: dict[str, str] | None = None,
) -> LLMResponse:
    return LLMResponse(
        text="ok",
        parsed=None,
        usage=LLMUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens,
            total_tokens=input_tokens + output_tokens,
        ),
        latency_ms=12.3,
        provider=provider,
        model=model,
        finish_reason="stop",
        rate_limit_headers=rate_limit_headers or {},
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
async def test_request_too_large_rejected_locally_without_calling_provider() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider([_make_response()])
    fallback = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
    router = LLMRouter(
        _make_settings(fallback_enabled=True, max_request_tokens=6000, primary_max_completion=2000),
        primary_provider=primary,
        fallback_provider=fallback,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    # ~4500 input tokens (18,000 chars / 4) + 2000 max_completion = 6500 > 6000
    huge_request = _make_request(user_message="x" * 18000, max_output_tokens=2000)
    with pytest.raises(RequestTooLargeError) as exc_info:
        await router.generate(huge_request)

    assert exc_info.value.max_request_tokens == 6000
    assert exc_info.value.estimated_total_tokens > 6000
    assert len(primary.calls) == 0
    assert len(fallback.calls) == 0
    assert sleeps == []


@pytest.mark.asyncio
async def test_413_permanent_error_never_retried_and_never_falls_back() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider(
        [
            PermanentProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "payload too large",
                category="invalid_request",
                status_code=413,
            )
        ]
    )
    fallback = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
    router = LLMRouter(
        _make_settings(fallback_enabled=True),
        primary_provider=primary,
        fallback_provider=fallback,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    with pytest.raises(PermanentProviderError) as exc_info:
        await router.generate(_make_request())

    assert exc_info.value.status_code == 413
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0
    assert sleeps == []


@pytest.mark.asyncio
async def test_transient_retry_with_full_jitter_backoff_and_retry_after() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    jitter_calls: list[tuple[float, float]] = []

    def deterministic_rand(low: float, high: float) -> float:
        jitter_calls.append((low, high))
        return high * 0.5

    primary = FakeProvider(
        [
            TransientProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "rate limit",
                retry_after=3.5,
                status_code=429,
            ),
            TransientProviderError("groq", "openai/gpt-oss-120b", "server busy", status_code=503),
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
    assert jitter_calls == [(0.0, 1.0), (0.0, 2.0)]
    assert sleeps == [3.5, 1.0]
    usage_logs = [entry for entry in logs if entry.get("event") == "llm_usage"]
    assert len(usage_logs) == 1
    assert usage_logs[0]["retries"] == 2
    assert usage_logs[0]["reasoning_tokens"] == 20
    assert usage_logs[0]["fallback_used"] is False


@pytest.mark.asyncio
async def test_permanent_error_never_retries_and_never_falls_back() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider(
        [
            PermanentProviderError(
                "groq",
                "openai/gpt-oss-120b",
                "invalid api key",
                category="auth",
                status_code=401,
            ),
        ]
    )
    fallback = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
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
    fallback = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
    router = LLMRouter(
        _make_settings(fallback_enabled=True, task_budget=1000),
        primary_provider=primary,
        fallback_provider=fallback,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    await router.generate(_make_request(task_id="t-budget", max_output_tokens=500))
    assert router.budget.used_tokens("t-budget") == 700

    with pytest.raises(BudgetExceededError) as exc_info:
        await router.generate(_make_request(task_id="t-budget", max_output_tokens=400))

    assert exc_info.value.used_tokens == 700
    assert exc_info.value.budget == 1000
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 0


@pytest.mark.asyncio
async def test_rpd_and_tpd_exhausted_refuse_call_and_reconcile_actual_tokens() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    today_la = pacific_date_key()

    rpd_store = InMemoryDailyQuotaStore(
        initial_counts={("groq:openai/gpt-oss-120b", today_la): 1000}
    )
    primary_unused = FakeProvider([_make_response()])
    router_rpd = LLMRouter(
        _make_settings(primary_rpd=1000),
        primary_provider=primary_unused,
        daily_quota_store=rpd_store,
        sleep=fake_sleep,
        clock=clock,
    )
    with pytest.raises(RateLimitExceededError) as exc_rpd:
        await router_rpd.generate(_make_request())
    assert exc_rpd.value.limit_kind == "rpd_exhausted"
    assert len(primary_unused.calls) == 0

    # TPD tracking: reserve estimated, reconcile to actual, refuse when exhausted
    tpd_store = InMemoryDailyQuotaStore(
        initial_tokens={("groq:openai/gpt-oss-120b", today_la): 900}
    )
    primary_tpd = FakeProvider([_make_response(input_tokens=100, output_tokens=50)])
    router_tpd = LLMRouter(
        _make_settings(primary_tpd=1500),
        primary_provider=primary_tpd,
        daily_quota_store=tpd_store,
        sleep=fake_sleep,
        clock=clock,
    )
    # 900 + (est_in ~12 + max_out 500) = 1412 <= 1500 -> runs, reconciles to 900 + 150 = 1050
    await router_tpd.generate(_make_request(max_output_tokens=500))
    assert tpd_store.get_tokens("groq:openai/gpt-oss-120b", today_la) == 1050

    # Next call: 1050 + (~12 + 500) = 1562 > 1500 -> refused locally as tpd_exhausted
    with pytest.raises(RateLimitExceededError) as exc_tpd:
        await router_tpd.generate(_make_request(max_output_tokens=500))
    assert exc_tpd.value.limit_kind == "tpd_exhausted"
    assert len(primary_tpd.calls) == 1


@pytest.mark.asyncio
async def test_rpm_sliding_window_and_groq_header_truth_sync() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    primary = FakeProvider(
        [
            _make_response(
                rate_limit_headers={
                    "x-ratelimit-remaining-requests": "29",
                    "x-ratelimit-remaining-tokens": "100",
                    "x-ratelimit-reset-tokens": "4.0s",
                }
            ),
            _make_response(),
        ]
    )
    router = LLMRouter(
        _make_settings(primary_rpm=30, max_wait_seconds=10.0),
        primary_provider=primary,
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )

    # First call succeeds and headers report only 100 remaining tokens with 4.0s reset
    await router.generate(_make_request(task_id="t1", max_output_tokens=500))
    # Second call needs ~512 tokens > 100 remaining -> waits 4.0s per Groq header truth
    await router.generate(_make_request(task_id="t2", max_output_tokens=500))
    assert sleeps == [4.0]


@pytest.mark.asyncio
async def test_fallback_disabled_by_default_and_per_model_quotas_when_enabled() -> None:
    clock, fake_sleep, sleeps = _make_clock_and_sleep()
    transient = TransientProviderError("groq", "openai/gpt-oss-120b", "down", status_code=503)

    # Disabled by default -> raises after retries without calling fallback
    primary_1 = FakeProvider([transient, transient, transient])
    fallback_1 = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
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

    # Enabled -> secondary Groq model has its own per-model quota bucket
    today_la = pacific_date_key()
    quota_store = InMemoryDailyQuotaStore()
    primary_2 = FakeProvider([transient, transient, transient])
    fallback_2 = FakeProvider(
        [
            _make_response(
                provider="groq",
                model="openai/gpt-oss-20b",
                input_tokens=80,
                output_tokens=40,
                reasoning_tokens=15,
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
        daily_quota_store=quota_store,
        sleep=fake_sleep,
        clock=clock,
        rand_fn=lambda _a, b: b,
    )

    with structlog.testing.capture_logs() as logs:
        res = await router_enabled.generate(_make_request(reasoning_effort="low"))

    assert res.provider == "groq"
    assert res.model == "openai/gpt-oss-20b"
    assert len(primary_2.calls) == 3
    assert len(fallback_2.calls) == 1
    assert fallback_2.calls[0].reasoning_effort == "low"
    assert sleeps
    assert quota_store.get_count("groq:openai/gpt-oss-120b", today_la) == 3
    assert quota_store.get_count("groq:openai/gpt-oss-20b", today_la) == 1
    assert quota_store.get_tokens("groq:openai/gpt-oss-20b", today_la) == 120

    usage = [entry for entry in logs if entry.get("event") == "llm_usage"][-1]
    assert usage["fallback_used"] is True
    assert usage["provider"] == "groq"
    assert usage["model"] == "openai/gpt-oss-20b"
    assert usage["input_tokens"] == 80
    assert usage["output_tokens"] == 40
    assert usage["reasoning_tokens"] == 15
    assert usage["estimated_cost"] == round((80 / 1e6) * 0.5 + (40 / 1e6) * 1.5, 8)


@pytest.mark.asyncio
async def test_structured_output_retries_at_most_once_and_counts_budget() -> None:
    clock, fake_sleep, _sleeps = _make_clock_and_sleep()
    bad_usage = LLMUsage(input_tokens=60, output_tokens=20, reasoning_tokens=10, total_tokens=80)
    err = StructuredOutputError("groq", "openai/gpt-oss-120b", "bad schema", usage=bad_usage)

    primary_ok = FakeProvider([err, _make_response(input_tokens=60, output_tokens=30)])
    router_ok = LLMRouter(
        _make_settings(fallback_enabled=True, task_budget=5000),
        primary_provider=primary_ok,
        fallback_provider=FakeProvider([_make_response(model="openai/gpt-oss-20b")]),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=fake_sleep,
        clock=clock,
    )
    with structlog.testing.capture_logs() as logs:
        await router_ok.generate(_make_request(task_id="t-struct", response_schema=DummySchema))

    assert len(primary_ok.calls) == 2
    assert router_ok.budget.used_tokens("t-struct") == 170
    usage = [entry for entry in logs if entry.get("event") == "llm_usage"][0]
    assert usage["retries"] == 1
    assert usage["input_tokens"] == 120
    assert usage["output_tokens"] == 50

    primary_fail = FakeProvider([err, err])
    fallback_unused = FakeProvider([_make_response(model="openai/gpt-oss-20b")])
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
        "reasoning_tokens",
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
    assert "super-secret-groq-key" not in serialized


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
async def test_redis_daily_quota_store_tracks_rpd_and_tpd_per_model() -> None:
    from llm.rate_limit import RedisDailyQuotaStore

    # 2026-12-12T06:30:00Z is 2026-12-11T22:30:00-08:00 in America/Los_Angeles
    utc_dt = datetime(2026, 12, 12, 6, 30, 0, tzinfo=UTC)
    day_key = pacific_date_key(utc_dt)
    assert day_key == "2026-12-11"

    redis_mock = MagicMock()
    redis_mock.eval = AsyncMock(side_effect=[1, 0, 1, 0, 350])
    store = RedisDailyQuotaStore(redis_mock)

    quota_key = "groq:openai/gpt-oss-120b"
    assert await store.reserve(quota_key, day_key, 1000) is True
    assert await store.reserve(quota_key, day_key, 1000) is False
    assert await store.reserve_tokens(quota_key, day_key, 500, 200000) is True
    assert await store.reserve_tokens(quota_key, day_key, 500, 200000) is False
    await store.reconcile_tokens(quota_key, day_key, 500, 350)

    expected_rpd_key = "llm:rpd:groq:openai/gpt-oss-120b:2026-12-11"
    expected_tpd_key = "llm:tpd:groq:openai/gpt-oss-120b:2026-12-11"
    assert redis_mock.eval.call_args_list[0].args[2] == expected_rpd_key
    assert redis_mock.eval.call_args_list[2].args[2] == expected_tpd_key
    assert redis_mock.eval.call_args_list[4].args[2] == expected_tpd_key
    assert redis_mock.eval.call_args_list[4].args[3] == "-150"


@pytest.mark.asyncio
async def test_router_never_instantiates_fallback_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from llm.groq import GroqProvider
    from llm.router import create_router

    roles_initialized: list[str] = []
    original_init = GroqProvider.__init__

    def tracked_init(
        self: GroqProvider,
        settings: WorkerSettings,
        *,
        role: Any = "primary",
        client: Any = None,
    ) -> None:
        roles_initialized.append(str(role))
        original_init(self, settings, role=role, client=client)

    monkeypatch.setattr(GroqProvider, "__init__", tracked_init)

    transient = TransientProviderError("groq", "openai/gpt-oss-120b", "down", status_code=503)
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
    assert "fallback" not in roles_initialized

    with pytest.raises(TransientProviderError):
        await router.generate(_make_request())

    assert "fallback" not in roles_initialized
    assert len(primary.calls) == 3
