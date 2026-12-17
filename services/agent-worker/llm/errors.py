from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from llm.base import LLMUsage

PermanentErrorCategory = Literal["auth", "invalid_request", "unsupported_model", "other"]
RateLimitKind = Literal["rpd_exhausted", "tpd_exhausted", "rpm_window", "tpm_window"]


class LLMProviderError(RuntimeError):
    """Base error raised by LLM provider adapters and the router."""

    def __init__(self, provider: str, model: str, detail: str) -> None:
        self.provider = provider
        self.model = model
        self.detail = detail
        super().__init__(f"[{provider}:{model}] {detail}")


class TransientProviderError(LLMProviderError):
    """Retryable provider failure (rate limit, temporary outage, or timeout)."""

    def __init__(
        self,
        provider: str,
        model: str,
        detail: str,
        *,
        retry_after: float | None = None,
        status_code: int | None = None,
        is_daily_quota: bool = False,
        rate_limit_headers: dict[str, str] | None = None,
    ) -> None:
        self.retry_after = retry_after
        self.status_code = status_code
        self.is_daily_quota = is_daily_quota
        self.rate_limit_headers: dict[str, str] = dict(rate_limit_headers or {})
        super().__init__(provider, model, detail)


class PermanentProviderError(LLMProviderError):
    """Non-retryable provider failure (auth, invalid request, unsupported model)."""

    def __init__(
        self,
        provider: str,
        model: str,
        detail: str,
        *,
        category: PermanentErrorCategory = "other",
        status_code: int | None = None,
    ) -> None:
        self.category = category
        self.status_code = status_code
        super().__init__(provider, model, detail)


class StructuredOutputError(LLMProviderError):
    """Raised when model output fails JSON decoding or local Pydantic validation."""

    def __init__(
        self,
        provider: str,
        model: str,
        detail: str,
        *,
        raw_length: int = 0,
        usage: LLMUsage | None = None,
    ) -> None:
        self.raw_length = raw_length
        self.usage = usage
        super().__init__(provider, model, detail)


class BudgetExceededError(LLMProviderError):
    """Raised when a task's or node's token budget would be exceeded."""

    def __init__(
        self,
        provider: str,
        model: str,
        *,
        task_id: str,
        used_tokens: int,
        requested_tokens: int,
        budget: int,
        node: str | None = None,
    ) -> None:
        self.task_id = task_id
        self.used_tokens = used_tokens
        self.requested_tokens = requested_tokens
        self.budget = budget
        self.node = node
        scope = f"Node '{node}' on task '{task_id}'" if node else f"Task '{task_id}'"
        super().__init__(
            provider,
            model,
            (
                f"{scope} token budget exceeded: "
                f"used={used_tokens} + requested={requested_tokens} > budget={budget}"
            ),
        )


class RequestTooLargeError(LLMProviderError):
    """Raised locally before calling a provider when estimated request tokens exceed cap."""

    def __init__(
        self,
        provider: str,
        model: str,
        *,
        estimated_input_tokens: int,
        max_completion_tokens: int,
        max_request_tokens: int,
    ) -> None:
        self.estimated_input_tokens = estimated_input_tokens
        self.max_completion_tokens = max_completion_tokens
        self.estimated_total_tokens = estimated_input_tokens + max_completion_tokens
        self.max_request_tokens = max_request_tokens
        super().__init__(
            provider,
            model,
            (
                f"Estimated request tokens ({self.estimated_total_tokens} = "
                f"input {estimated_input_tokens} + max_completion {max_completion_tokens}) "
                f"exceed LLM_MAX_REQUEST_TOKENS ({max_request_tokens})"
            ),
        )


class RateLimitExceededError(LLMProviderError):
    """Raised when RPD is exhausted or an RPM/TPM wait exceeds the configured ceiling."""

    def __init__(
        self,
        provider: str,
        model: str,
        detail: str,
        *,
        limit_kind: RateLimitKind,
        limit: int,
        wait_seconds: float | None = None,
    ) -> None:
        self.limit_kind = limit_kind
        self.limit = limit
        self.wait_seconds = wait_seconds
        super().__init__(provider, model, detail)
