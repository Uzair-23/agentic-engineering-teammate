from __future__ import annotations

import json
import os
import re

import httpx
import pytest
import structlog
from pydantic import PostgresDsn, RedisDsn

from app.core.config import Settings
from app.core.logging import REDACTED_VALUE, configure_logging, redact_sensitive_fields
from app.main import create_app


def _make_settings(*, environment: str = "development") -> Settings:
    db_url = (
        os.environ.get("TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "postgresql+asyncpg://appuser:pass@127.0.0.1:5434/teammate_test"
    )
    redis_url = (
        os.environ.get("TEST_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or "redis://127.0.0.1:6380/0"
    )
    if environment == "development":
        return Settings(
            ENVIRONMENT="development",
            LOG_LEVEL="INFO",
            DATABASE_URL=PostgresDsn(db_url),
            REDIS_URL=RedisDsn(redis_url),
            CORS_ORIGINS=["http://localhost:3000"],
            DEV_USER_EMAIL="dev-user@example.com",
        )
    from pydantic import AnyHttpUrl, SecretStr

    return Settings(
        ENVIRONMENT=environment,  # type: ignore[arg-type]
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(db_url),
        REDIS_URL=RedisDsn(redis_url),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
        AUTH_MODE="github",
        GITHUB_APP_CLIENT_ID="Iv1.test",
        GITHUB_APP_CLIENT_SECRET=SecretStr("test-secret"),
        WEB_BASE_URL=AnyHttpUrl("http://localhost:3000"),
        ALLOWED_GITHUB_LOGINS=["alice"],
    )


def test_redaction_processor_masks_sensitive_keys_recursively() -> None:
    logger = structlog.stdlib.get_logger("test")
    event = {
        "event": "test_event",
        "request_id": "req-1",
        "github_token": "ghp_secret",
        "client_Secret": "top-secret",
        "db_password": "pw",
        "gemini_api_key": "key-123",
        "Authorization": "Bearer abc",
        "nested": {
            "nested_token": "tok-2",
            "safe": "visible",
            "items": [{"api_key": "nested-key"}, "plain"],
        },
        "tuple_items": ({"password": "pw2"}, "ok"),
    }

    redacted = redact_sensitive_fields(logger, "info", event)

    assert redacted["event"] == "test_event"
    assert redacted["request_id"] == "req-1"
    assert redacted["github_token"] == REDACTED_VALUE
    assert redacted["client_Secret"] == REDACTED_VALUE
    assert redacted["db_password"] == REDACTED_VALUE
    assert redacted["gemini_api_key"] == REDACTED_VALUE
    assert redacted["Authorization"] == REDACTED_VALUE
    assert redacted["nested"] == {
        "nested_token": REDACTED_VALUE,
        "safe": "visible",
        "items": [{"api_key": REDACTED_VALUE}, "plain"],
    }
    assert redacted["tuple_items"] == ({"password": REDACTED_VALUE}, "ok")


def test_configure_logging_json_in_production_and_console_in_development(
    capsys: pytest.CaptureFixture[str],
) -> None:
    structlog.contextvars.clear_contextvars()
    try:
        configure_logging("production", "INFO")
        structlog.contextvars.bind_contextvars(request_id="req-prod-1")
        structlog.stdlib.get_logger("test.prod").info("prod_event", api_key="secret-api-key")

        prod_line = capsys.readouterr().out.strip().splitlines()[-1]
        parsed = json.loads(prod_line)
        assert parsed["event"] == "prod_event"
        assert parsed["request_id"] == "req-prod-1"
        assert parsed["api_key"] == REDACTED_VALUE
        assert "secret-api-key" not in prod_line

        structlog.contextvars.clear_contextvars()
        configure_logging("development", "INFO")
        structlog.contextvars.bind_contextvars(request_id="req-dev-1")
        structlog.stdlib.get_logger("test.dev").info("dev_event", password="my-dev-password")

        dev_out = capsys.readouterr().out
        assert "dev_event" in dev_out
        assert "req-dev-1" in dev_out
        assert REDACTED_VALUE in dev_out
        assert "my-dev-password" not in dev_out
        with pytest.raises(json.JSONDecodeError):
            json.loads(dev_out.strip().splitlines()[-1])
    finally:
        structlog.contextvars.clear_contextvars()


@pytest.mark.asyncio
async def test_request_id_echoed_for_safe_inbound_header(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = create_app(settings=_make_settings(environment="production"))

    @app.get("/_test/log")
    async def emit_log() -> dict[str, str]:
        structlog.stdlib.get_logger("test.route").info("inside_route")
        return {"ok": "true"}

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(
                "/_test/log",
                headers={"X-Request-ID": "req-abc_123.4"},
            )

        assert response.status_code == 200
        assert response.headers.get("X-Request-ID") == "req-abc_123.4"

        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line]
        server_lines = [entry for entry in lines if entry.get("logger") != "httpx"]
        assert {entry.get("event") for entry in server_lines} >= {"inside_route", "http_request"}
        assert all(entry["request_id"] == "req-abc_123.4" for entry in server_lines)
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inbound_header",
    [
        None,
        "",
        "a" * 65,
        "bad id with spaces",
        "bad/slash",
        "bad;semicolon",
    ],
)
async def test_request_id_generated_when_missing_or_unsafe(
    capsys: pytest.CaptureFixture[str],
    inbound_header: str | None,
) -> None:
    app = create_app(settings=_make_settings(environment="production"))
    transport = httpx.ASGITransport(app=app)
    headers = {"X-Request-ID": inbound_header} if inbound_header is not None else {}

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/health", headers=headers)

        assert response.status_code == 200
        generated_id = response.headers.get("X-Request-ID")
        assert generated_id is not None
        assert generated_id != inbound_header
        assert re.fullmatch(r"[0-9a-f]{32}", generated_id)

        lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines() if line]
        server_lines = [entry for entry in lines if entry.get("logger") != "httpx"]
        assert any(entry.get("event") == "http_request" for entry in server_lines)
        assert all(entry["request_id"] == generated_id for entry in server_lines)
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
