from __future__ import annotations

import pytest

from core.config import ConfigurationError, load_worker_settings

VALID_WORKER_ENV: dict[str, str] = {
    "GROQ_API_KEY": "fake-groq-key",
    "LLM_PRIMARY_PROVIDER": "groq",
    "LLM_PRIMARY_MODEL": "openai/gpt-oss-120b",
    "LLM_PRIMARY_RPM": "30",
    "LLM_PRIMARY_RPD": "1000",
    "LLM_PRIMARY_TPM": "8000",
    "LLM_PRIMARY_TPD": "200000",
    "LLM_PRIMARY_MAX_COMPLETION_TOKENS": "2000",
    "LLM_FALLBACK_PROVIDER": "groq",
    "LLM_FALLBACK_MODEL": "openai/gpt-oss-20b",
    "LLM_FALLBACK_ENABLED": "false",
    "LLM_FALLBACK_RPM": "30",
    "LLM_FALLBACK_RPD": "1000",
    "LLM_FALLBACK_TPM": "8000",
    "LLM_FALLBACK_TPD": "200000",
    "LLM_FALLBACK_MAX_COMPLETION_TOKENS": "2000",
    "LLM_MAX_REQUEST_TOKENS": "6000",
    "TASK_TOKEN_BUDGET": "30000",
    "LLM_REQUEST_TIMEOUT_SECONDS": "60",
}

OPTIONAL_WITH_DEFAULTS = {
    "LLM_FALLBACK_ENABLED",
    "LLM_PRIMARY_MAX_COMPLETION_TOKENS",
    "LLM_FALLBACK_MAX_COMPLETION_TOKENS",
    "LLM_MAX_REQUEST_TOKENS",
}


def _set_valid_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str] | None = None,
) -> None:
    for key in [*VALID_WORKER_ENV.keys(), "ENVIRONMENT", "LOG_LEVEL"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in VALID_WORKER_ENV.items():
        monkeypatch.setenv(key, value)
    if overrides:
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)


def test_load_worker_settings_succeeds_with_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)

    settings = load_worker_settings()

    assert settings.LLM_PRIMARY_PROVIDER == "groq"
    assert settings.LLM_PRIMARY_MODEL == "openai/gpt-oss-120b"
    assert settings.LLM_PRIMARY_RPM == 30
    assert settings.LLM_PRIMARY_RPD == 1000
    assert settings.LLM_PRIMARY_TPM == 8000
    assert settings.LLM_PRIMARY_TPD == 200000
    assert settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS == 2000
    assert settings.LLM_MAX_REQUEST_TOKENS == 6000
    assert settings.LLM_FALLBACK_ENABLED is False
    assert settings.TASK_TOKEN_BUDGET == 30000
    assert settings.LLM_REQUEST_TIMEOUT_SECONDS == 60.0
    assert "fake-groq-key" not in repr(settings)


REQUIRED_KEYS = [key for key in VALID_WORKER_ENV if key not in OPTIONAL_WITH_DEFAULTS]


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


def test_optional_defaults_apply_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    for key in OPTIONAL_WITH_DEFAULTS:
        monkeypatch.delenv(key, raising=False)

    settings = load_worker_settings()
    assert settings.LLM_FALLBACK_ENABLED is False
    assert settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS == 2000
    assert settings.LLM_FALLBACK_MAX_COMPLETION_TOKENS == 2000
    assert settings.LLM_MAX_REQUEST_TOKENS == 6000
    assert settings.PLAN_MAX_STEPS == 12
    assert settings.PLAN_MAX_FILES == 10
    assert settings.node_token_budgets()["create_plan"] == 12000
    assert settings.node_token_budgets()["repair_plan"] == 5000


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("GROQ_API_KEY", "   "),
        ("LLM_PRIMARY_PROVIDER", "gemini"),
        ("LLM_PRIMARY_PROVIDER", "ollama"),
        ("LLM_PRIMARY_MODEL", "   "),
        ("LLM_FALLBACK_PROVIDER", "openai"),
        ("LLM_PRIMARY_RPM", "0"),
        ("LLM_PRIMARY_TPD", "0"),
        ("LLM_PRIMARY_MAX_COMPLETION_TOKENS", "4001"),
        ("LLM_FALLBACK_MAX_COMPLETION_TOKENS", "4001"),
        ("LLM_MAX_REQUEST_TOKENS", "2000"),
        ("TASK_TOKEN_BUDGET", "-10"),
        ("LLM_REQUEST_TIMEOUT_SECONDS", "0"),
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
    assert "fake-groq-key" not in message
