from __future__ import annotations

from typing import Literal

PermanentErrorCategory = Literal["auth", "invalid_request", "unsupported_model", "other"]


class LLMProviderError(RuntimeError):
    """Base error raised by LLM provider adapters."""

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
    ) -> None:
        self.retry_after = retry_after
        self.status_code = status_code
        self.is_daily_quota = is_daily_quota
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
    ) -> None:
        self.raw_length = raw_length
        super().__init__(provider, model, detail)
