from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Literal

import groq
import httpx
import structlog
from pydantic import BaseModel

from core.config import WorkerSettings
from llm._utils import (
    build_strict_json_schema,
    classify_permanent_category,
    extract_ratelimit_headers,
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

_LOGGER = structlog.get_logger("agent_worker.llm.groq")

# Groq models that support strict token-level constrained decoding for json_schema.
STRICT_JSON_SCHEMA_MODELS: frozenset[str] = frozenset(
    {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    }
)


def _extract_groq_usage(parsed: Any) -> LLMUsage:
    usage = getattr(parsed, "usage", None)
    input_tokens = max(0, int(getattr(usage, "prompt_tokens", 0) or 0))
    completion_tokens = max(0, int(getattr(usage, "completion_tokens", 0) or 0))
    details = getattr(usage, "completion_tokens_details", None)
    reasoning_raw = getattr(details, "reasoning_tokens", None) if details is not None else None
    if reasoning_raw is None:
        reasoning_raw = getattr(usage, "reasoning_tokens", 0)
    reasoning_tokens = max(0, int(reasoning_raw or 0))

    # OpenAI-compatible usage typically includes reasoning_tokens inside completion_tokens;
    # if a payload reports reasoning_tokens separately exceeding completion_tokens, include them.
    output_tokens = (
        completion_tokens
        if completion_tokens >= reasoning_tokens
        else completion_tokens + reasoning_tokens
    )
    raw_total = getattr(usage, "total_tokens", None)
    total_tokens = max(
        max(0, int(raw_total)) if raw_total is not None else 0,
        input_tokens + output_tokens,
    )
    return LLMUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=total_tokens,
    )


def _extract_finish_reason(parsed: Any) -> str | None:
    choices = getattr(parsed, "choices", None) or []
    if not choices:
        return None
    reason = getattr(choices[0], "finish_reason", None)
    return str(reason) if reason is not None else None


def _extract_text(parsed: Any) -> str:
    choices = getattr(parsed, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    return str(content) if content is not None else ""


class GroqProvider:
    """Groq adapter using the official AsyncGroq SDK (chat.completions)."""

    def __init__(
        self,
        settings: WorkerSettings,
        *,
        role: Literal["primary", "fallback", "review"] = "primary",
        client: Any | None = None,
    ) -> None:
        if role == "fallback":
            if not settings.LLM_FALLBACK_ENABLED:
                raise PermanentProviderError(
                    settings.LLM_FALLBACK_PROVIDER,
                    settings.LLM_FALLBACK_MODEL,
                    "GroqProvider fallback requires LLM_FALLBACK_ENABLED=true",
                    category="other",
                )
            self._provider = settings.LLM_FALLBACK_PROVIDER
            self._model = settings.LLM_FALLBACK_MODEL
            self._max_completion_tokens = settings.LLM_FALLBACK_MAX_COMPLETION_TOKENS
        elif role == "review":
            self._provider = settings.LLM_PRIMARY_PROVIDER
            self._model = settings.LLM_REVIEW_MODEL or settings.LLM_PRIMARY_MODEL
            self._max_completion_tokens = settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS
        else:
            self._provider = settings.LLM_PRIMARY_PROVIDER
            self._model = settings.LLM_PRIMARY_MODEL
            self._max_completion_tokens = settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS

        api_key = settings.GROQ_API_KEY.get_secret_value().strip()
        if not api_key:
            raise PermanentProviderError(
                self._provider,
                self._model,
                "GROQ_API_KEY must be set when GroqProvider is instantiated",
                category="auth",
            )

        self._timeout_seconds = settings.LLM_REQUEST_TIMEOUT_SECONDS
        self._api_key = api_key
        self._client: Any = (
            client
            if client is not None
            else groq.AsyncGroq(
                api_key=self._api_key,
                timeout=self._timeout_seconds,
                max_retries=0,
            )
        )

    def _effective_max_completion_tokens(self, requested: int | None) -> int:
        if requested is None:
            return self._max_completion_tokens
        return min(requested, self._max_completion_tokens)

    def _build_messages(self, request: LLMRequest) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": request.system_message},
            {"role": "user", "content": request.user_message},
        ]

    def _build_response_format(self, schema: type[BaseModel]) -> dict[str, Any]:
        is_strict = self._model in STRICT_JSON_SCHEMA_MODELS
        schema_dict = build_strict_json_schema(schema) if is_strict else schema.model_json_schema()
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "strict": is_strict,
                "schema": schema_dict,
            },
        }

    def _map_error(self, exc: Exception) -> tuple[LLMProviderError, dict[str, str]]:
        if isinstance(exc, LLMProviderError):
            return exc, {}

        response = getattr(exc, "response", None)
        rate_headers = extract_ratelimit_headers(getattr(response, "headers", None))
        detail = sanitize_error_detail(exc, self._api_key)

        if isinstance(exc, (TimeoutError, groq.APITimeoutError, httpx.TimeoutException)):
            return (
                TransientProviderError(
                    self._provider,
                    self._model,
                    f"Request timed out after {self._timeout_seconds}s",
                    status_code=504,
                    rate_limit_headers=rate_headers,
                ),
                rate_headers,
            )
        if isinstance(exc, (groq.APIConnectionError, httpx.ConnectError, ConnectionError, OSError)):
            return (
                TransientProviderError(
                    self._provider,
                    self._model,
                    detail,
                    rate_limit_headers=rate_headers,
                ),
                rate_headers,
            )

        status_code_raw = getattr(exc, "status_code", None) or getattr(exc, "code", None)
        status_code = int(status_code_raw) if isinstance(status_code_raw, int) else None
        retry_after = extract_retry_after(exc)

        # HTTP 413 from Groq means a single payload exceeds TPM cap; permanent for this request.
        if status_code == 413:
            return (
                PermanentProviderError(
                    self._provider,
                    self._model,
                    detail,
                    category="invalid_request",
                    status_code=413,
                ),
                rate_headers,
            )

        if isinstance(exc, groq.RateLimitError) or status_code == 429:
            lowered = detail.lower()
            is_daily = any(
                marker in lowered
                for marker in ("per day", "per_day", "requestsperday", "daily", "rpd", "tpd")
            )
            return (
                TransientProviderError(
                    self._provider,
                    self._model,
                    detail,
                    retry_after=retry_after,
                    status_code=429,
                    is_daily_quota=is_daily,
                    rate_limit_headers=rate_headers,
                ),
                rate_headers,
            )

        if isinstance(exc, groq.InternalServerError) or (
            status_code is not None and (status_code >= 500 or status_code in {408, 409, 425})
        ):
            return (
                TransientProviderError(
                    self._provider,
                    self._model,
                    detail,
                    retry_after=retry_after,
                    status_code=status_code,
                    rate_limit_headers=rate_headers,
                ),
                rate_headers,
            )

        if isinstance(
            exc,
            (
                groq.AuthenticationError,
                groq.PermissionDeniedError,
                groq.BadRequestError,
                groq.NotFoundError,
                groq.UnprocessableEntityError,
            ),
        ) or (status_code is not None and 400 <= status_code < 500):
            return (
                PermanentProviderError(
                    self._provider,
                    self._model,
                    detail,
                    category=classify_permanent_category(status_code, detail),
                    status_code=status_code,
                ),
                rate_headers,
            )

        return (
            PermanentProviderError(
                self._provider,
                self._model,
                detail,
                category="other",
                status_code=status_code,
            ),
            rate_headers,
        )

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Invoke Groq chat.completions and validate structured output when requested."""
        started_at = time.perf_counter()
        messages = self._build_messages(request)
        max_completion_tokens = self._effective_max_completion_tokens(request.max_output_tokens)

        create_kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": request.temperature,
            "max_completion_tokens": max_completion_tokens,
            "reasoning_effort": request.reasoning_effort,
            # Exclude reasoning text from the response; never store chain-of-thought text.
            "include_reasoning": False,
        }
        if request.response_schema is not None:
            create_kwargs["response_format"] = self._build_response_format(request.response_schema)

        rate_headers: dict[str, str] = {}
        try:
            completions = self._client.chat.completions
            if hasattr(completions, "with_raw_response"):
                raw_response = await asyncio.wait_for(
                    completions.with_raw_response.create(**create_kwargs),
                    timeout=self._timeout_seconds,
                )
                rate_headers = extract_ratelimit_headers(
                    getattr(raw_response, "headers", None),
                )
                maybe_parsed = raw_response.parse()
                parsed_response = (
                    await maybe_parsed if inspect.isawaitable(maybe_parsed) else maybe_parsed
                )
            else:
                parsed_response = await asyncio.wait_for(
                    completions.create(**create_kwargs),
                    timeout=self._timeout_seconds,
                )

            raw_text = _extract_text(parsed_response)
            usage = _extract_groq_usage(parsed_response)
            finish_reason = _extract_finish_reason(parsed_response)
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
            mapped, err_headers = self._map_error(exc)
            headers_to_log = err_headers or rate_headers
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
                max_completion_tokens=max_completion_tokens,
                reasoning_effort=request.reasoning_effort,
                latency_ms=latency_ms,
                error_type=type(mapped).__name__,
                status_code=getattr(mapped, "status_code", None),
                ratelimit_headers=headers_to_log,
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
            max_completion_tokens=max_completion_tokens,
            reasoning_effort=request.reasoning_effort,
            structured=request.response_schema is not None,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            total_tokens=usage.total_tokens,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            ratelimit_headers=rate_headers,
        )
        return LLMResponse(
            text=raw_text,
            parsed=parsed,
            usage=usage,
            latency_ms=latency_ms,
            provider=self._provider,
            model=self._model,
            finish_reason=finish_reason,
            rate_limit_headers=rate_headers,
        )
