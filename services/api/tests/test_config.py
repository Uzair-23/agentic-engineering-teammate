from __future__ import annotations

import pytest

from app.core.config import ConfigurationError, load_settings
from app.main import create_app

VALID_ENV: dict[str, str] = {
    "ENVIRONMENT": "development",
    "LOG_LEVEL": "INFO",
    "DATABASE_URL": "postgresql+psycopg://appuser:secret@localhost:5432/teammate",
    "REDIS_URL": "redis://localhost:6379/0",
    "CORS_ORIGINS": "http://localhost:3000,http://127.0.0.1:3000",
    "DEV_USER_EMAIL": "dev-user@example.com",
}


def _set_valid_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str] | None = None,
) -> None:
    for key in VALID_ENV:
        monkeypatch.delenv(key, raising=False)
    for key, value in VALID_ENV.items():
        monkeypatch.setenv(key, value)
    if overrides:
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)


def test_load_settings_succeeds_with_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(
        monkeypatch,
        {
            "ENVIRONMENT": " Staging ",
            "LOG_LEVEL": "debug",
        },
    )

    settings = load_settings()

    assert settings.ENVIRONMENT == "staging"
    assert settings.LOG_LEVEL == "DEBUG"
    assert (
        str(settings.DATABASE_URL) == "postgresql+psycopg://appuser:secret@localhost:5432/teammate"
    )
    assert str(settings.REDIS_URL) == "redis://localhost:6379/0"
    assert settings.CORS_ORIGINS == ["http://localhost:3000", "http://127.0.0.1:3000"]
    assert settings.DEV_USER_EMAIL == "dev-user@example.com"


def test_load_settings_accepts_json_cors_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(
        monkeypatch,
        {"CORS_ORIGINS": '["http://localhost:3000/", "https://app.example.com"]'},
    )

    settings = load_settings()

    assert settings.CORS_ORIGINS == ["http://localhost:3000", "https://app.example.com"]


def test_load_settings_rejects_all_missing_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in VALID_ENV:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    for key in VALID_ENV:
        assert key in message


@pytest.mark.parametrize("missing_key", list(VALID_ENV.keys()))
def test_load_settings_rejects_single_missing_var(
    monkeypatch: pytest.MonkeyPatch,
    missing_key: str,
) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.delenv(missing_key, raising=False)

    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()

    assert missing_key in str(exc_info.value)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("ENVIRONMENT", "local"),
        ("ENVIRONMENT", ""),
        ("LOG_LEVEL", "TRACE"),
        ("LOG_LEVEL", ""),
        ("DATABASE_URL", "mysql://user:super-secret@localhost:3306/app"),
        ("DATABASE_URL", "not-a-dsn"),
        ("REDIS_URL", "http://localhost:6379/0"),
        ("REDIS_URL", "not-a-redis-url"),
        ("CORS_ORIGINS", ""),
        ("CORS_ORIGINS", "[]"),
        ("CORS_ORIGINS", "[invalid-json"),
        ("CORS_ORIGINS", "not-a-url"),
        ("CORS_ORIGINS", "http://localhost:3000/api"),
        ("DEV_USER_EMAIL", "not-an-email"),
        ("DEV_USER_EMAIL", ""),
    ],
)
def test_load_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    bad_value: str,
) -> None:
    _set_valid_env(monkeypatch, {field: bad_value})

    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert field in message
    assert "super-secret" not in message


def test_create_app_fails_fast_when_config_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in VALID_ENV:
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ConfigurationError):
        create_app()
