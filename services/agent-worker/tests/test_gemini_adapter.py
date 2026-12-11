from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import structlog
from google.genai import errors as genai_errors
from pydantic import BaseModel, SecretStr

from core.config import WorkerSettings
from llm.base import LLMProvider, LLMRequest
from llm.errors import (
    PermanentProviderError,
    StructuredOutputError,
    TransientProviderError,
)
from llm.gemini import GeminiProvider


class SamplePlan(BaseModel):
    objective: str
    step_count: int


def _make_settings(*, timeout_seconds: float = 60.0) -> WorkerSettings:
    return WorkerSettings(
        GEMINI_API_KEY=SecretStr("super-secret-gemini-key"),
        GROQ_API_KEY=None,
        LLM_PRIMARY_PROVIDER="gemini",
        LLM_PRIMARY_MODEL="gemini-configured-model",
        LLM_PRIMARY_RPM=5,
        LLM_PRIMARY_RPD=20,
        LLM_PRIMARY_TPM=250000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-120b",
        LLM_FALLBACK_ENABLED=False,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        TASK_TOKEN_BUDGET=30000,
        LLM_REQUEST_TIMEOUT_SECONDS=timeout_seconds,
    )


def _make_mock_client(
    *,
    response: object | None = None,
    side_effect: BaseException | None = None,
) -> MagicMock:
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(
        return_value=response,
        side_effect=side_effect,
    )
    return client


def _make_sdk_response(
    *,
    text: str,
    prompt_tokens: int = 120,
    output_tokens: int = 45,
    total_tokens: int | None = 165,
    finish_reason: str = "STOP",
) -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        usage_metadata=SimpleNamespace(
            prompt_token_count=prompt_tokens,
            candidates_token_count=output_tokens,
            total_token_count=total_tokens,
        ),
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
    )


def _make_request(*, response_schema: type[BaseModel] | None = None) -> LLMRequest:
    return LLMRequest(
        task_id="task-123",
        run_id="run-456",
        node="investigate",
        system_message="CONFIDENTIAL_SYSTEM_PROMPT",
        user_message="CONFIDENTIAL_USER_PROMPT",
        response_schema=response_schema,
        max_output_tokens=512,
        temperature=0.1,
    )


@pytest.mark.asyncio
async def test_gemini_provider_plain_text_and_safe_logging() -> None:
    sdk_response = _make_sdk_response(text="Plain summary output")
    mock_client = _make_mock_client(response=sdk_response)
    provider: LLMProvider = GeminiProvider(_make_settings(), client=mock_client)

    with structlog.testing.capture_logs() as logs:
        result = await provider.generate(_make_request())

    assert result.text == "Plain summary output"
    assert result.parsed is None
    assert result.provider == "gemini"
    assert result.model == "gemini-configured-model"
    assert result.finish_reason == "STOP"
    assert result.usage.input_tokens == 120
    assert result.usage.output_tokens == 45
    assert result.usage.total_tokens == 165
    assert result.latency_ms >= 0.0

    call_kwargs = mock_client.aio.models.generate_content.call_args.kwargs
    assert call_kwargs["model"] == "gemini-configured-model"
    assert call_kwargs["contents"] == "CONFIDENTIAL_USER_PROMPT"
    assert call_kwargs["config"].system_instruction == "CONFIDENTIAL_SYSTEM_PROMPT"
    assert call_kwargs["config"].max_output_tokens == 512
    assert call_kwargs["config"].temperature == 0.1
    assert call_kwargs["config"].response_mime_type is None

    assert len(logs) == 1
    log_entry = logs[0]
    assert log_entry["event"] == "llm_call_completed"
    assert log_entry["system_chars"] == len("CONFIDENTIAL_SYSTEM_PROMPT")
    assert log_entry["user_chars"] == len("CONFIDENTIAL_USER_PROMPT")
    assert log_entry["output_chars"] == len("Plain summary output")
    assert log_entry["input_tokens"] == 120
    assert log_entry["output_tokens"] == 45
    serialized_log = repr(log_entry)
    assert "CONFIDENTIAL_SYSTEM_PROMPT" not in serialized_log
    assert "CONFIDENTIAL_USER_PROMPT" not in serialized_log
    assert "Plain summary output" not in serialized_log
    assert "super-secret-gemini-key" not in serialized_log


@pytest.mark.asyncio
async def test_gemini_provider_validates_structured_output_locally() -> None:
    sdk_response = _make_sdk_response(
        text='```json\n{"objective": "Fix validation", "step_count": 3}\n```',
    )
    mock_client = _make_mock_client(response=sdk_response)
    provider = GeminiProvider(_make_settings(), client=mock_client)

    result = await provider.generate(_make_request(response_schema=SamplePlan))

    assert isinstance(result.parsed, SamplePlan)
    assert result.parsed.objective == "Fix validation"
    assert result.parsed.step_count == 3
    call_cfg = mock_client.aio.models.generate_content.call_args.kwargs["config"]
    assert call_cfg.response_mime_type == "application/json"
    assert call_cfg.response_schema is SamplePlan


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "not json at all",
        '{"objective": "Missing step_count"}',
    ],
)
async def test_gemini_provider_raises_structured_output_error(bad_text: str) -> None:
    mock_client = _make_mock_client(response=_make_sdk_response(text=bad_text))
    provider = GeminiProvider(_make_settings(), client=mock_client)

    with pytest.raises(StructuredOutputError):
        await provider.generate(_make_request(response_schema=SamplePlan))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_category"),
    [
        (401, "auth"),
        (403, "auth"),
        (400, "invalid_request"),
        (404, "unsupported_model"),
    ],
)
async def test_gemini_provider_maps_permanent_errors_and_redacts_key(
    status_code: int,
    expected_category: str,
) -> None:
    api_err = genai_errors.ClientError(
        status_code,
        {"error": {"message": "Bad request with super-secret-gemini-key", "status": "ERR"}},
        None,
    )
    mock_client = _make_mock_client(side_effect=api_err)
    provider = GeminiProvider(_make_settings(), client=mock_client)

    with pytest.raises(PermanentProviderError) as exc_info:
        await provider.generate(_make_request())

    assert exc_info.value.category == expected_category
    assert exc_info.value.status_code == status_code
    assert "super-secret-gemini-key" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_gemini_provider_maps_rate_limit_with_retry_after() -> None:
    http_res = httpx.Response(
        429,
        headers={"Retry-After": "12.5"},
        request=httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models"),
    )
    api_err = genai_errors.ClientError(
        429,
        {"error": {"message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
        http_res,
    )
    mock_client = _make_mock_client(side_effect=api_err)
    provider = GeminiProvider(_make_settings(), client=mock_client)

    with pytest.raises(TransientProviderError) as exc_info:
        await provider.generate(_make_request())

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == 12.5


@pytest.mark.asyncio
async def test_gemini_provider_maps_server_and_timeout_errors() -> None:
    server_err = genai_errors.ServerError(
        503,
        {"error": {"message": "Service unavailable", "status": "UNAVAILABLE"}},
        None,
    )
    provider_503 = GeminiProvider(
        _make_settings(),
        client=_make_mock_client(side_effect=server_err),
    )
    with pytest.raises(TransientProviderError) as err_503:
        await provider_503.generate(_make_request())
    assert err_503.value.status_code == 503

    provider_timeout = GeminiProvider(
        _make_settings(timeout_seconds=0.5),
        client=_make_mock_client(side_effect=TimeoutError("timed out")),
    )
    with pytest.raises(TransientProviderError) as err_timeout:
        await provider_timeout.generate(_make_request())
    assert err_timeout.value.status_code == 504
