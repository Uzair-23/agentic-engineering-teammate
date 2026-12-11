from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import structlog
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from core.config import WorkerSettings
from llm._utils import (
    classify_permanent_category,
    extract_retry_after,
    parse_structured_output,
    sanitize_error_detail,
)
from llm.base import LLMRequest, LLMResponse, LLMUsage
from llm.errors import (
    LLMProviderError,
    PermanentProviderError,
    TransientProviderError,
)

_LOGGER = structlog.get_logger("agent_worker.llm.gemini")


def _extract_finish_reason(response: Any) -> str | None:
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return None
    reason = getattr(candidates[0], "finish_reason", None)
    if reason is None:
        return None
    value = getattr(reason, "value", None)
    return str(value) if value is not None else str(reason)


def _extract_usage(response: Any) -> LLMUsage:
    usage = getattr(response, "usage_metadata", None)
    input_tokens = max(0, int(getattr(usage, "prompt_token_count", 0) or 0))
    output_tokens = max(0, int(getattr(usage, "candidates_token_count", 0) or 0))
    raw_total = getattr(usage, "total_token_count", None)
    total_tokens = max(0, int(raw_total)) if raw_total is not None else input_tokens + output_tokens
    return LLMUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


class GeminiProvider:
    """Gemini adapter using the official google-genai SDK generateContent API."""

    def __init__(self, settings: WorkerSettings, *, client: Any | None = None) -> None:
        self._provider = settings.LLM_PRIMARY_PROVIDER
        self._model = settings.LLM_PRIMARY_MODEL
        self._timeout_seconds = settings.LLM_REQUEST_TIMEOUT_SECONDS
        self._api_key = settings.GEMINI_API_KEY.get_secret_value().strip()
        self._client: Any = client if client is not None else genai.Client(api_key=self._api_key)

    def _build_config(self, request: LLMRequest) -> genai_types.GenerateContentConfig:
        if request.response_schema is not None:
            return genai_types.GenerateContentConfig(
                system_instruction=request.system_message,
                temperature=request.temperature,
                max_output_tokens=request.max_output_tokens,
                response_mime_type="application/json",
                response_schema=request.response_schema,
            )
        return genai_types.GenerateContentConfig(
            system_instruction=request.system_message,
            temperature=request.temperature,
            max_output_tokens=request.max_output_tokens,
        )

    def _map_error(self, exc: Exception) -> LLMProviderError:
        if isinstance(exc, LLMProviderError):
            return exc

        detail = sanitize_error_detail(exc, self._api_key)
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            return TransientProviderError(
                self._provider,
                self._model,
                f"Request timed out after {self._timeout_seconds}s",
                status_code=504,
            )
        if isinstance(exc, (httpx.ConnectError, ConnectionError, OSError)):
            return TransientProviderError(
                self._provider,
                self._model,
                detail,
            )

        status_code_raw = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        status_code = int(status_code_raw) if isinstance(status_code_raw, int) else None
        retry_after = extract_retry_after(exc)

        if status_code == 429 or "resource_exhausted" in detail.lower():
            lowered = detail.lower()
            is_daily = any(
                marker in lowered
                for marker in ("per day", "per_day", "requestsperday", "daily", "rpd")
            )
            return TransientProviderError(
                self._provider,
                self._model,
                detail,
                retry_after=retry_after,
                status_code=429,
                is_daily_quota=is_daily,
            )

        if isinstance(exc, genai_errors.ServerError) or (
            status_code is not None and (status_code >= 500 or status_code in {408, 409, 425})
        ):
            return TransientProviderError(
                self._provider,
                self._model,
                detail,
                retry_after=retry_after,
                status_code=status_code,
            )

        if isinstance(exc, genai_errors.ClientError) or (
            status_code is not None and 400 <= status_code < 500
        ):
            return PermanentProviderError(
                self._provider,
                self._model,
                detail,
                category=classify_permanent_category(status_code, detail),
                status_code=status_code,
            )

        return PermanentProviderError(
            self._provider,
            self._model,
            detail,
            category="other",
            status_code=status_code,
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Invoke Gemini generateContent and validate structured output when requested."""
        started_at = time.perf_counter()
        config = self._build_config(request)

        try:
            raw_response = await asyncio.wait_for(
                self._client.aio.models.generate_content(
                    model=self._model,
                    contents=request.user_message,
                    config=config,
                ),
                timeout=self._timeout_seconds,
            )
            raw_text = str(getattr(raw_response, "text", None) or "")
            usage = _extract_usage(raw_response)
            finish_reason = _extract_finish_reason(raw_response)
            parsed = (
                parse_structured_output(
                    provider=self._provider,
                    model=self._model,
                    raw_text=raw_text,
                    schema=request.response_schema,
                    usage=usage,
                )
                if request.response_schema is not None
                else None
            )
        except Exception as exc:
            mapped = self._map_error(exc)
            latency_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
            _LOGGER.warning(
                "llm_call_failed",
                task_id=request.task_id,
                run_id=request.run_id,
                node=request.node,
                provider=self._provider,
                model=self._model,
                system_chars=len(request.system_message),
                user_chars=len(request.user_message),
                latency_ms=latency_ms,
                error_type=type(mapped).__name__,
                status_code=getattr(mapped, "status_code", None),
            )
            raise mapped from exc

        latency_ms = round((time.perf_counter() - started_at) * 1000.0, 2)
        _LOGGER.info(
            "llm_call_completed",
            task_id=request.task_id,
            run_id=request.run_id,
            node=request.node,
            provider=self._provider,
            model=self._model,
            system_chars=len(request.system_message),
            user_chars=len(request.user_message),
            output_chars=len(raw_text),
            structured=request.response_schema is not None,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
        )
        return LLMResponse(
            text=raw_text,
            parsed=parsed,
            usage=usage,
            latency_ms=latency_ms,
            provider=self._provider,
            model=self._model,
            finish_reason=finish_reason,
        )
