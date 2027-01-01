from __future__ import annotations

from pathlib import Path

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

GITHUB_AND_LIMIT_KEYS: tuple[str, ...] = (
    "GITHUB_INTEGRATION_ENABLED",
    "GITHUB_APP_ID",
    "GITHUB_APP_SLUG",
    "GITHUB_APP_PRIVATE_KEY_PATH",
    "GITHUB_WEBHOOK_SECRET",
    "STATE_SIGNING_SECRET",
    "WEB_BASE_URL",
    "GITHUB_API_BASE_URL",
    "REPO_MAX_SIZE_MB",
    "REPO_MAX_FILE_COUNT",
    "ISSUE_MAX_COMMENTS",
    "ISSUE_MAX_BODY_CHARS",
)


def _set_valid_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str] | None = None,
) -> None:
    for key in (*VALID_ENV.keys(), *GITHUB_AND_LIMIT_KEYS):
        monkeypatch.delenv(key, raising=False)
    for key, value in VALID_ENV.items():
        monkeypatch.setenv(key, value)
    if overrides:
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)


def _valid_github_env(pem_path: Path) -> dict[str, str]:
    return {
        "GITHUB_INTEGRATION_ENABLED": "true",
        "GITHUB_APP_ID": "123456",
        "GITHUB_APP_SLUG": "teammate-dev-app",
        "GITHUB_APP_PRIVATE_KEY_PATH": str(pem_path),
        "GITHUB_WEBHOOK_SECRET": "whsec-super-secret-value",
        "STATE_SIGNING_SECRET": "state-signing-secret-32-chars-minimum",
        "WEB_BASE_URL": "http://localhost:3000",
    }


def test_load_settings_succeeds_with_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(
        monkeypatch,
        {
            "ENVIRONMENT": " Staging ",
            "LOG_LEVEL": "debug",
            "AUTH_MODE": "github",
            "GITHUB_APP_CLIENT_ID": "Iv1.testclientid",
            "GITHUB_APP_CLIENT_SECRET": "test-client-secret",
            "WEB_BASE_URL": "https://staging.example.com",
            "ALLOWED_GITHUB_LOGINS": "octocat",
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
    for key in (*VALID_ENV.keys(), *GITHUB_AND_LIMIT_KEYS):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(ConfigurationError):
        create_app()


def test_github_and_limit_defaults_when_integration_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_valid_env(
        monkeypatch,
        {
            "GITHUB_INTEGRATION_ENABLED": "false",
            "GITHUB_APP_ID": "",
            "GITHUB_APP_SLUG": "",
            "GITHUB_APP_PRIVATE_KEY_PATH": "/run/secrets/nonexistent-github-app.pem",
            "GITHUB_WEBHOOK_SECRET": "",
            "STATE_SIGNING_SECRET": "",
            "WEB_BASE_URL": "",
        },
    )

    settings = load_settings()

    assert settings.GITHUB_INTEGRATION_ENABLED is False
    assert settings.GITHUB_APP_ID is None
    assert settings.GITHUB_APP_SLUG is None
    assert Path("/run/secrets/nonexistent-github-app.pem") == settings.GITHUB_APP_PRIVATE_KEY_PATH
    assert settings.GITHUB_WEBHOOK_SECRET is None
    assert settings.STATE_SIGNING_SECRET is None
    assert settings.WEB_BASE_URL is None
    assert str(settings.GITHUB_API_BASE_URL).rstrip("/") == "https://api.github.com"
    assert settings.REPO_MAX_SIZE_MB == 50
    assert settings.REPO_MAX_FILE_COUNT == 1000
    assert settings.ISSUE_MAX_COMMENTS == 50
    assert settings.ISSUE_MAX_BODY_CHARS == 16000


def test_load_settings_succeeds_when_github_integration_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pem_path = tmp_path / "github-app.pem"
    pem_path.write_text("placeholder-private-key-material", encoding="utf-8")

    _set_valid_env(
        monkeypatch,
        {
            **_valid_github_env(pem_path),
            "GITHUB_API_BASE_URL": "https://github.example.com/api/v3",
            "REPO_MAX_SIZE_MB": "64",
            "REPO_MAX_FILE_COUNT": "1200",
            "ISSUE_MAX_COMMENTS": "25",
            "ISSUE_MAX_BODY_CHARS": "12000",
        },
    )

    settings = load_settings()

    assert settings.GITHUB_INTEGRATION_ENABLED is True
    assert settings.GITHUB_APP_ID == 123456
    assert settings.GITHUB_APP_SLUG == "teammate-dev-app"
    assert pem_path == settings.GITHUB_APP_PRIVATE_KEY_PATH
    assert settings.GITHUB_WEBHOOK_SECRET is not None
    assert settings.GITHUB_WEBHOOK_SECRET.get_secret_value() == "whsec-super-secret-value"
    assert settings.STATE_SIGNING_SECRET is not None
    assert (
        settings.STATE_SIGNING_SECRET.get_secret_value() == "state-signing-secret-32-chars-minimum"
    )
    assert str(settings.WEB_BASE_URL).rstrip("/") == "http://localhost:3000"
    assert str(settings.GITHUB_API_BASE_URL).rstrip("/") == "https://github.example.com/api/v3"
    assert settings.REPO_MAX_SIZE_MB == 64
    assert settings.REPO_MAX_FILE_COUNT == 1200
    assert settings.ISSUE_MAX_COMMENTS == 25
    assert settings.ISSUE_MAX_BODY_CHARS == 12000


@pytest.mark.parametrize(
    "missing_key",
    [
        "GITHUB_APP_ID",
        "GITHUB_APP_SLUG",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_WEBHOOK_SECRET",
        "STATE_SIGNING_SECRET",
        "WEB_BASE_URL",
    ],
)
def test_github_enabled_requires_all_github_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing_key: str,
) -> None:
    pem_path = tmp_path / "github-app.pem"
    pem_path.write_text("placeholder-private-key-material", encoding="utf-8")

    env = _valid_github_env(pem_path)
    env.pop(missing_key)
    _set_valid_env(monkeypatch, env)

    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()

    assert missing_key in str(exc_info.value)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("GITHUB_APP_ID", "0"),
        ("GITHUB_APP_ID", "-5"),
        ("GITHUB_APP_ID", "abc"),
        ("GITHUB_APP_SLUG", "invalid slug!"),
        ("GITHUB_APP_SLUG", "-leading-hyphen"),
        ("GITHUB_WEBHOOK_SECRET", "too-short"),
        ("STATE_SIGNING_SECRET", "too-short-secret"),
        ("WEB_BASE_URL", "not-a-url"),
        ("WEB_BASE_URL", "http://localhost:3000/?q=1"),
        ("GITHUB_API_BASE_URL", ""),
        ("GITHUB_API_BASE_URL", "ftp://api.github.com"),
        ("GITHUB_API_BASE_URL", "https://api.github.com?token=abc"),
        ("REPO_MAX_SIZE_MB", "0"),
        ("REPO_MAX_FILE_COUNT", "0"),
        ("ISSUE_MAX_COMMENTS", "0"),
        ("ISSUE_MAX_BODY_CHARS", "0"),
    ],
)
def test_github_and_limit_settings_reject_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    field: str,
    bad_value: str,
) -> None:
    pem_path = tmp_path / "github-app.pem"
    pem_path.write_text("placeholder-private-key-material", encoding="utf-8")

    env = _valid_github_env(pem_path)
    env[field] = bad_value
    _set_valid_env(monkeypatch, env)

    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()

    message = str(exc_info.value)
    assert field in message
    if bad_value:
        assert bad_value not in message


def test_github_enabled_rejects_missing_directory_and_empty_private_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "missing.pem"
    _set_valid_env(monkeypatch, _valid_github_env(missing_path))
    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()
    assert "GITHUB_APP_PRIVATE_KEY_PATH" in str(exc_info.value)

    _set_valid_env(monkeypatch, _valid_github_env(tmp_path))
    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()
    assert "GITHUB_APP_PRIVATE_KEY_PATH" in str(exc_info.value)

    empty_pem = tmp_path / "empty.pem"
    empty_pem.write_text("", encoding="utf-8")
    _set_valid_env(monkeypatch, _valid_github_env(empty_pem))
    with pytest.raises(ConfigurationError) as exc_info:
        load_settings()
    assert "GITHUB_APP_PRIVATE_KEY_PATH" in str(exc_info.value)
