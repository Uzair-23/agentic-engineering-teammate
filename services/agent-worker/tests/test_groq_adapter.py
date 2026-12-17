from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import groq
import httpx
import pytest
import structlog
from pydantic import BaseModel, SecretStr

from core.config import WorkerSettings
from llm.base import LLMProvider, LLMRequest, ReasoningEffort
from llm.errors import (
    PermanentProviderError,
    StructuredOutputError,
    TransientProviderError,
)
from llm.groq import GroqProvider


class SamplePlan(BaseModel):
    objective: str
    step_count: int
    note: str | None = None


def _make_settings(
    *,
    primary_model: str = "openai/gpt-oss-120b",
    fallback_enabled: bool = False,
    fallback_model: str = "openai/gpt-oss-20b",
    max_completion_tokens: int = 2000,
    timeout_seconds: float = 60.0,
) -> WorkerSettings:
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("super-secret-groq-key"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL=primary_model,
        LLM_PRIMARY_RPM=30,
        LLM_PRIMARY_RPD=1000,
        LLM_PRIMARY_TPM=8000,
        LLM_PRIMARY_TPD=200000,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=max_completion_tokens,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL=fallback_model,
        LLM_FALLBACK_ENABLED=fallback_enabled,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=max_completion_tokens,
        LLM_MAX_REQUEST_TOKENS=6000,
        TASK_TOKEN_BUDGET=30000,
        LLM_REQUEST_TIMEOUT_SECONDS=timeout_seconds,
    )


def _make_raw_response(
    *,
    text: str,
    prompt_tokens: int = 150,
    completion_tokens: int = 420,
    reasoning_tokens: int = 300,
    total_tokens: int | None = 570,
    headers: dict[str, str] | None = None,
) -> SimpleNamespace:
    parsed = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=text, reasoning="INTERNAL_CHAIN_OF_THOUGHT"),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            completion_tokens_details=SimpleNamespace(reasoning_tokens=reasoning_tokens),
        ),
    )

    async def _async_parse() -> Any:
        return parsed

    return SimpleNamespace(
        headers=headers
        if headers is not None
        else {
            "x-ratelimit-remaining-requests": "29",
            "x-ratelimit-remaining-tokens": "6400",
            "x-ratelimit-reset-tokens": "9.5s",
        },
        parse=_async_parse,
    )


def _make_mock_client(
    *,
    raw_response: object | None = None,
    side_effect: BaseException | None = None,
) -> MagicMock:
    client = MagicMock()
    client.chat.completions.with_raw_response.create = AsyncMock(
        return_value=raw_response,
        side_effect=side_effect,
    )
    return client


def _make_request(
    *,
    max_output_tokens: int | None = 5000,
    response_schema: type[BaseModel] | None = None,
    reasoning_effort: ReasoningEffort = "medium",
) -> LLMRequest:
    return LLMRequest(
        task_id="task-1",
        run_id="run-1",
        node="review",
        system_message="CONFIDENTIAL_SYSTEM_PROMPT",
        user_message="CONFIDENTIAL_USER_PROMPT",
        response_schema=response_schema,
        max_output_tokens=max_output_tokens,
        temperature=0.0,
        reasoning_effort=reasoning_effort,
    )


def test_groq_primary_instantiates_when_fallback_disabled_and_fallback_refuses() -> None:
    settings = _make_settings(fallback_enabled=False)
    primary = GroqProvider(settings, role="primary", client=_make_mock_client())
    assert isinstance(primary, GroqProvider)

    with pytest.raises(PermanentProviderError):
        GroqProvider(settings, role="fallback")


@pytest.mark.asyncio
async def test_groq_primary_enforces_cap_reasoning_params_and_no_reasoning_text() -> None:
    raw_resp = _make_raw_response(text="Primary answer")
    mock_client = _make_mock_client(raw_response=raw_resp)
    provider: LLMProvider = GroqProvider(
        _make_settings(max_completion_tokens=2000),
        role="primary",
        client=mock_client,
    )

    with structlog.testing.capture_logs() as logs:
        res = await provider.generate(
            _make_request(max_output_tokens=5000, reasoning_effort="high")
        )

    assert res.text == "Primary answer"
    assert res.provider == "groq"
    assert res.model == "openai/gpt-oss-120b"
    assert res.usage.input_tokens == 150
    assert res.usage.output_tokens == 420
    assert res.usage.reasoning_tokens == 300
    assert res.usage.total_tokens == 570
    assert res.rate_limit_headers == {
        "x-ratelimit-remaining-requests": "29",
        "x-ratelimit-remaining-tokens": "6400",
        "x-ratelimit-reset-tokens": "9.5s",
    }

    call_kwargs = mock_client.chat.completions.with_raw_response.create.call_args.kwargs
    assert call_kwargs["model"] == "openai/gpt-oss-120b"
    assert call_kwargs["max_completion_tokens"] == 2000
    assert call_kwargs["reasoning_effort"] == "high"
    assert call_kwargs["include_reasoning"] is False
    assert "reasoning_format" not in call_kwargs

    completed = [entry for entry in logs if entry.get("event") == "llm_call_completed"][0]
    assert completed["reasoning_tokens"] == 300
    assert completed["reasoning_effort"] == "high"
    serialized = repr(logs)
    assert "CONFIDENTIAL_SYSTEM_PROMPT" not in serialized
    assert "CONFIDENTIAL_USER_PROMPT" not in serialized
    assert "Primary answer" not in serialized
    assert "INTERNAL_CHAIN_OF_THOUGHT" not in serialized
    assert "super-secret-groq-key" not in serialized
    assert "INTERNAL_CHAIN_OF_THOUGHT" not in repr(res)


@pytest.mark.asyncio
async def test_groq_provider_accounts_for_separate_reasoning_tokens() -> None:
    raw_resp = _make_raw_response(
        text="Done",
        prompt_tokens=100,
        completion_tokens=50,
        reasoning_tokens=200,
        total_tokens=None,
    )
    provider = GroqProvider(_make_settings(), client=_make_mock_client(raw_response=raw_resp))

    res = await provider.generate(_make_request(max_output_tokens=500))

    assert res.usage.reasoning_tokens == 200
    assert res.usage.output_tokens == 250
    assert res.usage.total_tokens == 350


@pytest.mark.asyncio
async def test_groq_provider_uses_json_schema_strict_mode_and_validates_locally() -> None:
    ok_resp = _make_raw_response(
        text='{"objective": "Patch bug", "step_count": 2, "note": null}',
    )
    mock_client = _make_mock_client(raw_response=ok_resp)
    ok_provider = GroqProvider(
        _make_settings(primary_model="openai/gpt-oss-120b"),
        client=mock_client,
    )

    ok_res = await ok_provider.generate(_make_request(response_schema=SamplePlan))
    assert isinstance(ok_res.parsed, SamplePlan)
    assert ok_res.parsed.step_count == 2

    call_kwargs = mock_client.chat.completions.with_raw_response.create.call_args.kwargs
    resp_fmt = call_kwargs["response_format"]
    assert resp_fmt["type"] == "json_schema"
    assert resp_fmt["json_schema"]["name"] == "SamplePlan"
    assert resp_fmt["json_schema"]["strict"] is True
    assert resp_fmt["json_schema"]["schema"]["additionalProperties"] is False
    assert set(resp_fmt["json_schema"]["schema"]["required"]) == {
        "objective",
        "step_count",
        "note",
    }

    # Non-strict model sets strict=False
    best_effort_client = _make_mock_client(raw_response=ok_resp)
    best_effort_provider = GroqProvider(
        _make_settings(primary_model="llama-3.3-70b-versatile"),
        client=best_effort_client,
    )
    await best_effort_provider.generate(_make_request(response_schema=SamplePlan))
    be_fmt = best_effort_client.chat.completions.with_raw_response.create.call_args.kwargs[
        "response_format"
    ]
    assert be_fmt["json_schema"]["strict"] is False

    # Always validates locally with Pydantic
    bad_resp = _make_raw_response(
        text='{"objective": "Missing count"}',
        prompt_tokens=90,
        completion_tokens=110,
        reasoning_tokens=70,
        total_tokens=200,
    )
    bad_provider = GroqProvider(_make_settings(), client=_make_mock_client(raw_response=bad_resp))
    with pytest.raises(StructuredOutputError) as exc_info:
        await bad_provider.generate(_make_request(response_schema=SamplePlan))
    assert exc_info.value.usage is not None
    assert exc_info.value.usage.reasoning_tokens == 70
    assert exc_info.value.usage.total_tokens == 200


@pytest.mark.asyncio
async def test_groq_provider_maps_413_429_and_permanent_errors() -> None:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")

    resp_413 = httpx.Response(413, request=req)
    err_413 = groq.APIStatusError(
        "Request too large for TPM",
        response=resp_413,
        body={"error": {"message": "Request too large"}},
    )
    provider_413 = GroqProvider(_make_settings(), client=_make_mock_client(side_effect=err_413))
    with pytest.raises(PermanentProviderError) as exc_413:
        await provider_413.generate(_make_request())
    assert exc_413.value.status_code == 413
    assert exc_413.value.category == "invalid_request"

    resp_429 = httpx.Response(
        429,
        headers={
            "Retry-After": "14.5",
            "x-ratelimit-remaining-requests": "29",
            "x-ratelimit-remaining-tokens": "0",
            "x-ratelimit-reset-tokens": "14.5s",
        },
        request=req,
    )
    err_429 = groq.RateLimitError(
        "Rate limit reached",
        response=resp_429,
        body={"error": {"message": "Rate limit reached"}},
    )
    provider_429 = GroqProvider(_make_settings(), client=_make_mock_client(side_effect=err_429))

    with structlog.testing.capture_logs() as logs, pytest.raises(TransientProviderError) as exc_429:
        await provider_429.generate(_make_request())
    assert exc_429.value.status_code == 429
    assert exc_429.value.retry_after == 14.5
    assert exc_429.value.rate_limit_headers == {
        "retry-after": "14.5",
        "x-ratelimit-remaining-requests": "29",
        "x-ratelimit-remaining-tokens": "0",
        "x-ratelimit-reset-tokens": "14.5s",
    }
    failed_log = [entry for entry in logs if entry.get("event") == "llm_call_failed"][0]
    assert failed_log["ratelimit_headers"]["x-ratelimit-remaining-tokens"] == "0"

    resp_401 = httpx.Response(401, request=req)
    err_401 = groq.AuthenticationError(
        "Invalid super-secret-groq-key",
        response=resp_401,
        body=None,
    )
    provider_401 = GroqProvider(_make_settings(), client=_make_mock_client(side_effect=err_401))
    with pytest.raises(PermanentProviderError) as exc_401:
        await provider_401.generate(_make_request())
    assert exc_401.value.category == "auth"
    assert exc_401.value.status_code == 401
    assert "super-secret-groq-key" not in str(exc_401.value)

    resp_400 = httpx.Response(400, request=req)
    err_400 = groq.BadRequestError("Invalid request", response=resp_400, body=None)
    provider_400 = GroqProvider(_make_settings(), client=_make_mock_client(side_effect=err_400))
    with pytest.raises(PermanentProviderError) as exc_400:
        await provider_400.generate(_make_request())
    assert exc_400.value.category == "invalid_request"

    timeout_err = groq.APITimeoutError(request=req)
    provider_timeout = GroqProvider(
        _make_settings(),
        client=_make_mock_client(side_effect=timeout_err),
    )
    with pytest.raises(TransientProviderError) as exc_to:
        await provider_timeout.generate(_make_request())
    assert exc_to.value.status_code == 504
