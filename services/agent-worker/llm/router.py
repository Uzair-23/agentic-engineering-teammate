from __future__ import annotations

import asyncio
import inspect
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog

from core.config import WorkerSettings
from core.metrics import (
    LLM_CALL_DURATION_SECONDS,
    LLM_CALLS_TOTAL,
    LLM_RATE_LIMIT_WAIT_SECONDS_TOTAL,
    LLM_TOKENS_TOTAL,
)
from llm.base import LLMProvider, LLMRequest, LLMResponse
from llm.budget import TaskTokenBudget, estimate_input_tokens
from llm.errors import (
    BudgetExceededError,
    PermanentProviderError,
    RateLimitExceededError,
    RequestTooLargeError,
    StructuredOutputError,
    TransientProviderError,
)
from llm.groq import GroqProvider
from llm.rate_limit import (
    DailyQuotaStore,
    ProviderRateConfig,
    ProviderRateLimiter,
    SlidingWindowRateLimiter,
)

_LOGGER = structlog.get_logger("agent_worker.llm.router")


@dataclass
class _CallStats:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    retries: int = 0


class LLMRouter:
    """Central gateway for all hosted LLM calls with budgets, retries, limits, and fallback."""

    def __init__(
        self,
        settings: WorkerSettings,
        *,
        primary_provider: LLMProvider,
        daily_quota_store: DailyQuotaStore,
        fallback_provider: LLMProvider | None = None,
        fallback_factory: Callable[[], LLMProvider] | None = None,
        review_provider: LLMProvider | None = None,
        review_factory: Callable[[], LLMProvider] | None = None,
        budget_tracker: TaskTokenBudget | None = None,
        rate_limiter: ProviderRateLimiter | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        rand_fn: Callable[[float, float], float] | None = None,
        max_transient_retries: int | None = None,
        backoff_base_seconds: float = 1.0,
        backoff_max_seconds: float = 30.0,
        max_rate_limit_wait_seconds: float | None = None,
        max_structured_retries: int = 1,
        on_llm_call: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        on_rate_limit_wait: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        self._settings = settings
        self._primary = primary_provider
        # Strictly gate fallback instantiation on LLM_FALLBACK_ENABLED=true.
        if settings.LLM_FALLBACK_ENABLED:
            if fallback_provider is not None:
                self._fallback: LLMProvider | None = fallback_provider
            elif fallback_factory is not None:
                self._fallback = fallback_factory()
            else:
                self._fallback = None
        else:
            self._fallback = None

        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._clock = clock if clock is not None else time.monotonic
        self._rand_fn = rand_fn if rand_fn is not None else random.uniform
        self._max_transient_retries = (
            max_transient_retries
            if max_transient_retries is not None
            else settings.LLM_MAX_TRANSIENT_RETRIES
        )
        self._backoff_base_seconds = backoff_base_seconds
        self._backoff_max_seconds = backoff_max_seconds
        self._max_rate_limit_wait_seconds = (
            max_rate_limit_wait_seconds
            if max_rate_limit_wait_seconds is not None
            else settings.LLM_RATE_LIMIT_MAX_WAIT_SECONDS
        )
        self._max_structured_retries = max_structured_retries
        self._on_llm_call = on_llm_call
        self._on_rate_limit_wait = on_rate_limit_wait

        self._budget = (
            budget_tracker
            if budget_tracker is not None
            else TaskTokenBudget(
                settings.TASK_TOKEN_BUDGET,
                default_max_output_tokens=settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
                node_budgets=settings.node_token_budgets(),
            )
        )
        if rate_limiter is not None:
            self._rate_limiter = rate_limiter
        else:
            sliding = SlidingWindowRateLimiter(clock=self._clock, sleep=self._sleep)
            self._rate_limiter = ProviderRateLimiter(
                daily_quota_store,
                sliding_limiter=sliding,
            )

        self._primary_config = ProviderRateConfig(
            provider=settings.LLM_PRIMARY_PROVIDER,
            model=settings.LLM_PRIMARY_MODEL,
            rpm=settings.LLM_PRIMARY_RPM,
            rpd=settings.LLM_PRIMARY_RPD,
            tpm=settings.LLM_PRIMARY_TPM,
            tpd=settings.LLM_PRIMARY_TPD,
        )
        self._fallback_config = ProviderRateConfig(
            provider=settings.LLM_FALLBACK_PROVIDER,
            model=settings.LLM_FALLBACK_MODEL,
            rpm=settings.LLM_FALLBACK_RPM,
            rpd=settings.LLM_FALLBACK_RPD,
            tpm=settings.LLM_FALLBACK_TPM,
            tpd=settings.LLM_FALLBACK_TPD,
        )
        if settings.LLM_REVIEW_MODEL and settings.LLM_REVIEW_MODEL != settings.LLM_PRIMARY_MODEL:
            self._review_config: ProviderRateConfig | None = ProviderRateConfig(
                provider=settings.LLM_PRIMARY_PROVIDER,
                model=settings.LLM_REVIEW_MODEL,
                rpm=settings.LLM_PRIMARY_RPM,
                rpd=settings.LLM_PRIMARY_RPD,
                tpm=settings.LLM_PRIMARY_TPM,
                tpd=settings.LLM_PRIMARY_TPD,
            )
            if review_provider is not None:
                self._review: LLMProvider | None = review_provider
            elif review_factory is not None:
                self._review = review_factory()
            else:
                self._review = None
        else:
            self._review_config = None
            self._review = None

    @property
    def budget(self) -> TaskTokenBudget:
        return self._budget

    @property
    def fallback_provider(self) -> LLMProvider | None:
        return self._fallback

    def _effective_max_completion_tokens(self, request: LLMRequest, *, is_fallback: bool) -> int:
        cap = (
            self._settings.LLM_FALLBACK_MAX_COMPLETION_TOKENS
            if is_fallback
            else self._settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS
        )
        if request.max_output_tokens is None:
            return cap
        return min(request.max_output_tokens, cap)

    def _compute_backoff_delay(self, attempt: int, retry_after: float | None) -> float:
        cap = min(self._backoff_max_seconds, self._backoff_base_seconds * (2**attempt))
        jittered = self._rand_fn(0.0, cap)
        if retry_after is not None:
            return max(jittered, retry_after)
        return jittered

    def _estimate_cost(
        self,
        *,
        is_fallback: bool,
        input_tokens: int,
        output_tokens: int,
    ) -> float | None:
        if is_fallback:
            in_price = self._settings.LLM_FALLBACK_INPUT_PRICE_PER_MILLION
            out_price = self._settings.LLM_FALLBACK_OUTPUT_PRICE_PER_MILLION
        else:
            in_price = self._settings.LLM_PRIMARY_INPUT_PRICE_PER_MILLION
            out_price = self._settings.LLM_PRIMARY_OUTPUT_PRICE_PER_MILLION

        if in_price is None or out_price is None:
            return None
        cost = (input_tokens / 1_000_000.0) * in_price + (output_tokens / 1_000_000.0) * out_price
        return round(cost, 8)

    async def _invoke_with_timeout(
        self,
        provider: LLMProvider,
        rate_config: ProviderRateConfig,
        request: LLMRequest,
    ) -> LLMResponse:
        try:
            return await asyncio.wait_for(
                provider.generate(request),
                timeout=self._settings.LLM_REQUEST_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            raise TransientProviderError(
                rate_config.provider,
                rate_config.model,
                f"Request timed out after {self._settings.LLM_REQUEST_TIMEOUT_SECONDS}s",
                status_code=504,
            ) from exc

    async def _emit_rate_limit_wait(
        self,
        *,
        request: LLMRequest,
        rate_config: ProviderRateConfig,
        limit_kind: str,
        wait_seconds: float,
    ) -> None:
        LLM_RATE_LIMIT_WAIT_SECONDS_TOTAL.inc(
            max(0.0, wait_seconds),
            provider=rate_config.provider,
            model=rate_config.model,
            limit_kind=limit_kind,
        )
        if self._on_rate_limit_wait is None:
            return
        payload: dict[str, Any] = {
            "task_id": request.task_id,
            "run_id": request.run_id,
            "node": request.node,
            "provider": rate_config.provider,
            "model": rate_config.model,
            "limit_kind": limit_kind,
            "wait_seconds": round(wait_seconds, 3),
        }
        try:
            maybe_awaitable = self._on_rate_limit_wait(payload)
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception as exc:
            _LOGGER.warning("rate_limit_observer_failed", error_type=type(exc).__name__)

    async def _emit_llm_call(self, payload: dict[str, Any]) -> None:
        if self._on_llm_call is None:
            return
        try:
            maybe_awaitable = self._on_llm_call(payload)
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception as exc:
            _LOGGER.warning("llm_call_observer_failed", error_type=type(exc).__name__)

    async def _execute_provider(
        self,
        provider: LLMProvider,
        rate_config: ProviderRateConfig,
        request: LLMRequest,
        stats: _CallStats,
        *,
        is_fallback: bool,
    ) -> LLMResponse:
        """Run one provider with request cap, budgets, rate limits, retries, and 1 schema retry."""
        transient_attempts = 0
        structured_attempts = 0
        max_completion = self._effective_max_completion_tokens(request, is_fallback=is_fallback)

        while True:
            est_in = estimate_input_tokens(request)
            if est_in + max_completion > self._settings.LLM_MAX_REQUEST_TOKENS:
                raise RequestTooLargeError(
                    rate_config.provider,
                    rate_config.model,
                    estimated_input_tokens=est_in,
                    max_completion_tokens=max_completion,
                    max_request_tokens=self._settings.LLM_MAX_REQUEST_TOKENS,
                )

            est_in, out_res = self._budget.check_available(
                request,
                provider=rate_config.provider,
                model=rate_config.model,
                max_completion_tokens=max_completion,
            )

            async def _on_window_wait(kind: str, wait_seconds: float) -> None:
                await self._emit_rate_limit_wait(
                    request=request,
                    rate_config=rate_config,
                    limit_kind=kind,
                    wait_seconds=wait_seconds,
                )

            reservation = await self._rate_limiter.acquire(
                rate_config,
                estimated_tokens=est_in + out_res,
                max_wait_seconds=self._max_rate_limit_wait_seconds,
                on_wait=_on_window_wait,
            )

            try:
                response = await self._invoke_with_timeout(provider, rate_config, request)
            except StructuredOutputError as err:
                if err.usage is not None:
                    stats.input_tokens += err.usage.input_tokens
                    stats.output_tokens += err.usage.output_tokens
                    stats.reasoning_tokens += err.usage.reasoning_tokens
                    self._budget.record_usage(request.task_id, err.usage, node=request.node)
                    await self._rate_limiter.reconcile_tokens(reservation, err.usage.total_tokens)
                else:
                    self._budget.record_usage(
                        request.task_id,
                        None,
                        fallback_tokens=est_in,
                        node=request.node,
                    )
                    await self._rate_limiter.reconcile_tokens(reservation, est_in)

                if structured_attempts < self._max_structured_retries:
                    structured_attempts += 1
                    stats.retries += 1
                    continue
                raise
            except TransientProviderError as err:
                reconciled = 0 if err.status_code == 429 else est_in
                await self._rate_limiter.reconcile_tokens(reservation, reconciled)
                if err.rate_limit_headers:
                    self._rate_limiter.sync_from_headers(rate_config, err.rate_limit_headers)
                if err.is_daily_quota or transient_attempts >= self._max_transient_retries:
                    raise
                delay = self._compute_backoff_delay(transient_attempts, err.retry_after)
                if delay > self._max_rate_limit_wait_seconds:
                    raise
                if delay > 0.0:
                    if err.status_code == 429:
                        await self._emit_rate_limit_wait(
                            request=request,
                            rate_config=rate_config,
                            limit_kind="rate_limit_backoff",
                            wait_seconds=delay,
                        )
                    await self._sleep(delay)
                transient_attempts += 1
                stats.retries += 1
                continue
            except (
                PermanentProviderError,
                BudgetExceededError,
                RateLimitExceededError,
                RequestTooLargeError,
            ):
                await self._rate_limiter.reconcile_tokens(reservation, 0)
                raise

            stats.input_tokens += response.usage.input_tokens
            stats.output_tokens += response.usage.output_tokens
            stats.reasoning_tokens += response.usage.reasoning_tokens
            self._budget.record_usage(request.task_id, response.usage, node=request.node)
            await self._rate_limiter.reconcile_tokens(reservation, response.usage.total_tokens)
            if response.rate_limit_headers:
                self._rate_limiter.sync_from_headers(rate_config, response.rate_limit_headers)
            return response

    def _prepare_fallback_request(self, request: LLMRequest) -> LLMRequest:
        cap = self._settings.LLM_FALLBACK_MAX_COMPLETION_TOKENS
        effective_max = (
            min(request.max_output_tokens, cap) if request.max_output_tokens is not None else cap
        )
        return request.model_copy(update={"max_output_tokens": effective_max})

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Route a model request through budgets, rate limits, retries, and gated fallback."""
        started_at = self._clock()
        stats = _CallStats()
        fallback_used = False
        is_review_node = request.node == "review" or request.node.startswith("review:")
        use_review = is_review_node and self._review_config is not None and self._review is not None
        selected_provider = (
            self._review if use_review and self._review is not None else self._primary
        )
        selected_config = (
            self._review_config
            if use_review and self._review_config is not None
            else self._primary_config
        )
        active_provider = selected_config.provider
        active_model = selected_config.model
        outcome = "ok"

        try:
            try:
                return await self._execute_provider(
                    selected_provider,
                    selected_config,
                    request,
                    stats,
                    is_fallback=False,
                )
            except TransientProviderError:
                if not self._settings.LLM_FALLBACK_ENABLED or self._fallback is None:
                    raise

                fallback_used = True
                active_provider = self._fallback_config.provider
                active_model = self._fallback_config.model
                fallback_request = self._prepare_fallback_request(request)
                return await self._execute_provider(
                    self._fallback,
                    self._fallback_config,
                    fallback_request,
                    stats,
                    is_fallback=True,
                )
        except Exception as exc:
            outcome = type(exc).__name__
            raise
        finally:
            latency_ms = round(max(0.0, (self._clock() - started_at) * 1000.0), 2)
            estimated_cost = self._estimate_cost(
                is_fallback=fallback_used,
                input_tokens=stats.input_tokens,
                output_tokens=stats.output_tokens,
            )
            _LOGGER.info(
                "llm_usage",
                task_id=request.task_id,
                run_id=request.run_id,
                node=request.node,
                provider=active_provider,
                model=active_model,
                input_tokens=stats.input_tokens,
                output_tokens=stats.output_tokens,
                reasoning_tokens=stats.reasoning_tokens,
                latency_ms=latency_ms,
                retries=stats.retries,
                estimated_cost=estimated_cost,
                fallback_used=fallback_used,
                outcome=outcome,
            )
            LLM_CALLS_TOTAL.inc(
                provider=active_provider,
                model=active_model,
                node=request.node,
                outcome=outcome,
            )
            LLM_CALL_DURATION_SECONDS.observe(
                max(0.0, latency_ms / 1000.0),
                provider=active_provider,
                model=active_model,
                node=request.node,
            )
            if stats.input_tokens:
                LLM_TOKENS_TOTAL.inc(
                    float(stats.input_tokens),
                    provider=active_provider,
                    model=active_model,
                    node=request.node,
                    kind="input",
                )
            if stats.output_tokens:
                LLM_TOKENS_TOTAL.inc(
                    float(stats.output_tokens),
                    provider=active_provider,
                    model=active_model,
                    node=request.node,
                    kind="output",
                )
            if stats.reasoning_tokens:
                LLM_TOKENS_TOTAL.inc(
                    float(stats.reasoning_tokens),
                    provider=active_provider,
                    model=active_model,
                    node=request.node,
                    kind="reasoning",
                )
            await self._emit_llm_call(
                {
                    "task_id": request.task_id,
                    "run_id": request.run_id,
                    "node": request.node,
                    "provider": active_provider,
                    "model": active_model,
                    "input_tokens": stats.input_tokens,
                    "output_tokens": stats.output_tokens,
                    "reasoning_tokens": stats.reasoning_tokens,
                    "total_tokens": stats.input_tokens + stats.output_tokens,
                    "latency_ms": latency_ms,
                    "retries": stats.retries,
                    "estimated_cost": estimated_cost,
                    "fallback_used": fallback_used,
                    "outcome": outcome,
                }
            )


def create_router(
    settings: WorkerSettings,
    *,
    daily_quota_store: DailyQuotaStore,
    primary_provider: LLMProvider | None = None,
    fallback_factory: Callable[[], LLMProvider] | None = None,
    review_provider: LLMProvider | None = None,
    review_factory: Callable[[], LLMProvider] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] | None = None,
    on_llm_call: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    on_rate_limit_wait: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
) -> LLMRouter:
    """Build an LLMRouter with lazy fallback construction gated by LLM_FALLBACK_ENABLED."""
    resolved_primary = (
        primary_provider if primary_provider is not None else GroqProvider(settings, role="primary")
    )
    resolved_fallback_factory = (
        fallback_factory
        if fallback_factory is not None
        else (lambda: GroqProvider(settings, role="fallback"))
    )
    resolved_review_factory = (
        review_factory
        if review_factory is not None
        else (lambda: GroqProvider(settings, role="review"))
    )
    return LLMRouter(
        settings,
        primary_provider=resolved_primary,
        fallback_factory=resolved_fallback_factory,
        review_provider=review_provider,
        review_factory=resolved_review_factory,
        daily_quota_store=daily_quota_store,
        sleep=sleep,
        clock=clock,
        on_llm_call=on_llm_call,
        on_rate_limit_wait=on_rate_limit_wait,
    )
