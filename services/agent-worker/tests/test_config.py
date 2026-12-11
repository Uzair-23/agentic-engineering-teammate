from __future__ import annotations

import pytest

from core.config import ConfigurationError, load_worker_settings

VALID_WORKER_ENV: dict[str, str] = {
    "GEMINI_API_KEY": "fake-gemini-key",
    "LLM_PRIMARY_PROVIDER": "gemini",
    "LLM_PRIMARY_MODEL": "gemini-4-hydrogen",
    "LLM_PRIMARY_RPM": "5",
    "LLM_PRIMARY_RPD": "20",
    "LLM_PRIMARY_TPM": "250000",
    "LLM_FALLBACK_PROVIDER": "groq",
    "LLM_FALLBACK_MODEL": "openai/gpt-oss-120b",
    "LLM_FALLBACK_ENABLED": "false",
    "LLM_FALLBACK_RPM": "30",
    "LLM_FALLBACK_RPD": "1000",
    "LLM_FALLBACK_TPM": "8000",
    "LLM_FALLBACK_TPD": "200000",
    "TASK_TOKEN_BUDGET": "30000",
    "LLM_REQUEST_TIMEOUT_SECONDS": "60",
}


def _set_valid_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str] | None = None,
) -> None:
    for key in [*VALID_WORKER_ENV.keys(), "GROQ_API_KEY", "ENVIRONMENT", "LOG_LEVEL"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in VALID_WORKER_ENV.items():
        monkeypatch.setenv(key, value)
    if overrides:
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)


def test_load_worker_settings_succeeds_with_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)

    settings = load_worker_settings()

    assert settings.LLM_PRIMARY_PROVIDER == "gemini"
    assert settings.LLM_PRIMARY_MODEL == "gemini-4-hydrogen"
    assert settings.LLM_FALLBACK_ENABLED is False
    assert settings.TASK_TOKEN_BUDGET == 30000
    assert settings.LLM_REQUEST_TIMEOUT_SECONDS == 60.0
    assert "fake-gemini-key" not in repr(settings)


def test_load_worker_settings_requires_groq_key_when_fallback_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_valid_env(monkeypatch, {"LLM_FALLBACK_ENABLED": "true"})

    with pytest.raises(ConfigurationError) as exc_info:
        load_worker_settings()
    assert "GROQ_API_KEY" in str(exc_info.value)

    _set_valid_env(
        monkeypatch,
        {"LLM_FALLBACK_ENABLED": "true", "GROQ_API_KEY": "fake-groq-key"},
    )
    settings = load_worker_settings()
    assert settings.LLM_FALLBACK_ENABLED is True
    assert settings.GROQ_API_KEY is not None


REQUIRED_KEYS = [key for key in VALID_WORKER_ENV if key != "LLM_FALLBACK_ENABLED"]


@pytest.mark.parametrize("missing_key", REQUIRED_KEYS)
def test_load_worker_settings_rejects_missing_required_var(
    monkeypatch: pytest.MonkeyPatch,
    missing_key: str,
) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.delenv(missing_key, raising=False)

    with pytest.raises(ConfigurationError) as exc_info:
        load_worker_settings()
    assert missing_key in str(exc_info.value)


def test_llm_fallback_enabled_defaults_to_false(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.delenv("LLM_FALLBACK_ENABLED", raising=False)

    settings = load_worker_settings()
    assert settings.LLM_FALLBACK_ENABLED is False


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("GEMINI_API_KEY", "   "),
        ("LLM_PRIMARY_PROVIDER", "ollama"),
        ("LLM_PRIMARY_MODEL", "   "),
        ("LLM_FALLBACK_PROVIDER", "openai"),
        ("LLM_PRIMARY_RPM", "0"),
        ("TASK_TOKEN_BUDGET", "-10"),
        ("LLM_REQUEST_TIMEOUT_SECONDS", "0"),
        ("LLM_FALLBACK_MAX_COMPLETION_TOKENS", "4001"),
        ("ENVIRONMENT", "local"),
        ("LOG_LEVEL", "VERBOSE"),
    ],
)
def test_load_worker_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    bad_value: str,
) -> None:
    _set_valid_env(monkeypatch, {field: bad_value})

    with pytest.raises(ConfigurationError) as exc_info:
        load_worker_settings()

    message = str(exc_info.value)
    assert field in message
    assert "fake-gemini-key" not in message
