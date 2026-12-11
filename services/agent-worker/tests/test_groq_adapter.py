from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import groq
import httpx
import pytest
import structlog
from pydantic import BaseModel, SecretStr

from core.config import WorkerSettings
from llm.base import LLMProvider, LLMRequest
from llm.errors import (
    PermanentProviderError,
    StructuredOutputError,
    TransientProviderError,
)
from llm.groq import GroqProvider


class SamplePlan(BaseModel):
    objective: str
    step_count: int


def _make_settings(
    *,
    fallback_enabled: bool = True,
    max_completion_tokens: int = 2000,
    timeout_seconds: float = 60.0,
) -> WorkerSettings:
    return WorkerSettings(
        GEMINI_API_KEY=SecretStr("super-secret-gemini-key"),
        GROQ_API_KEY=SecretStr("super-secret-groq-key") if fallback_enabled else None,
        LLM_PRIMARY_PROVIDER="gemini",
        LLM_PRIMARY_MODEL="gemini-configured",
        LLM_PRIMARY_RPM=5,
        LLM_PRIMARY_RPD=20,
        LLM_PRIMARY_TPM=250000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="groq-configured-model",
        LLM_FALLBACK_ENABLED=fallback_enabled,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=max_completion_tokens,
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
                message=SimpleNamespace(content=text),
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
    return SimpleNamespace(
        headers=headers
        if headers is not None
        else {
            "x-ratelimit-remaining-requests": "29",
            "x-ratelimit-remaining-tokens": "6400",
            "x-ratelimit-reset-tokens": "9.5s",
        },
        parse=lambda: parsed,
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
    )


def test_groq_provider_refuses_instantiation_when_fallback_disabled() -> None:
    settings = _make_settings(fallback_enabled=False)

    with pytest.raises(PermanentProviderError):
        GroqProvider(settings)


@pytest.mark.asyncio
async def test_groq_provider_enforces_cap_reasoning_tokens_and_logs_ratelimit() -> None:
    raw_resp = _make_raw_response(text="Fallback answer")
    mock_client = _make_mock_client(raw_response=raw_resp)
    provider: LLMProvider = GroqProvider(
        _make_settings(fallback_enabled=True, max_completion_tokens=2000),
        client=mock_client,
    )

    with structlog.testing.capture_logs() as logs:
        res = await provider.generate(_make_request(max_output_tokens=5000))

    assert res.text == "Fallback answer"
    assert res.provider == "groq"
    assert res.model == "groq-configured-model"
    assert res.usage.input_tokens == 150
    assert res.usage.output_tokens == 420
    assert res.usage.reasoning_tokens == 300
    assert res.usage.total_tokens == 570

    call_kwargs = mock_client.chat.completions.with_raw_response.create.call_args.kwargs
    assert call_kwargs["model"] == "groq-configured-model"
    assert call_kwargs["max_completion_tokens"] == 2000

    completed = [entry for entry in logs if entry.get("event") == "llm_call_completed"][0]
    assert completed["reasoning_tokens"] == 300
    assert completed["ratelimit_remaining"] == {
        "x-ratelimit-remaining-requests": "29",
        "x-ratelimit-remaining-tokens": "6400",
    }
    serialized = repr(logs)
    assert "CONFIDENTIAL_SYSTEM_PROMPT" not in serialized
    assert "CONFIDENTIAL_USER_PROMPT" not in serialized
    assert "Fallback answer" not in serialized
    assert "super-secret-groq-key" not in serialized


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
async def test_groq_provider_structured_output_and_validation_error() -> None:
    ok_resp = _make_raw_response(
        text='```json\n{"objective": "Patch bug", "step_count": 2}\n```',
    )
    ok_provider = GroqProvider(_make_settings(), client=_make_mock_client(raw_response=ok_resp))
    ok_res = await ok_provider.generate(_make_request(response_schema=SamplePlan))
    assert isinstance(ok_res.parsed, SamplePlan)
    assert ok_res.parsed.step_count == 2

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
async def test_groq_provider_maps_429_retry_after_and_permanent_errors() -> None:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp_429 = httpx.Response(
        429,
        headers={
            "Retry-After": "14.5",
            "x-ratelimit-remaining-requests": "29",
            "x-ratelimit-remaining-tokens": "0",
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
    failed_log = [entry for entry in logs if entry.get("event") == "llm_call_failed"][0]
    assert failed_log["ratelimit_remaining"] == {
        "x-ratelimit-remaining-requests": "29",
        "x-ratelimit-remaining-tokens": "0",
    }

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
