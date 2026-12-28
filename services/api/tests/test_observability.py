from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import structlog
from pydantic import PostgresDsn, RedisDsn, SecretStr
from shared_schemas.metrics import MetricsRegistry

from app.core.config import Settings
from app.core.logging import REDACTED_VALUE, configure_logging, redact_sensitive_fields
from app.main import create_app


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENVIRONMENT": "test",
        "LOG_LEVEL": "INFO",
        "DATABASE_URL": PostgresDsn("postgresql+asyncpg://postgres:postgres@localhost:5432/test"),
        "REDIS_URL": RedisDsn("redis://localhost:6379/0"),
        "CORS_ORIGINS": ["http://localhost:3000"],
        "DEV_USER_EMAIL": "dev@example.com",
        "GITHUB_INTEGRATION_ENABLED": False,
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_metrics_endpoint_is_internal_only_and_emits_http_metrics() -> None:
    settings = _make_settings(METRICS_TOKEN=SecretStr("internal-scrape-secret"))
    app = create_app(settings=settings)

    class _FakeRedis:
        async def llen(self, _key: str) -> int:
            return 3

        async def aclose(self) -> None:
            return None

    @asynccontextmanager
    async def _empty_session() -> AsyncIterator[Any]:
        raise RuntimeError("no db in unit test")
        yield  # pragma: no cover

    app.state.redis_client = _FakeRedis()
    app.state.db_session_factory = _empty_session

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Hit health endpoint so HTTP request counters & histograms are populated
        health = await client.get("/health", headers={"X-Request-ID": "req-obs-123"})
        assert health.status_code == 200
        assert health.headers["X-Request-ID"] == "req-obs-123"

        # Proxied requests must be rejected (never routed publicly)
        proxied = await client.get(
            "/metrics",
            headers={
                "X-Forwarded-For": "203.0.113.10",
                "Authorization": "Bearer internal-scrape-secret",
            },
        )
        assert proxied.status_code == 403

        # Wrong token must be rejected
        wrong_tok = await client.get(
            "/metrics",
            headers={"Authorization": "Bearer wrong"},
        )
        assert wrong_tok.status_code == 403

        # Internal scrape with valid token succeeds
        ok = await client.get(
            "/metrics",
            headers={"Authorization": "Bearer internal-scrape-secret"},
        )
        assert ok.status_code == 200
        body = ok.text
        assert "api_http_requests_total" in body
        assert "api_http_request_duration_seconds_bucket" in body
        assert "api_celery_queue_depth" in body
        assert "internal-scrape-secret" not in body


def test_metrics_registry_rejects_forbidden_labels() -> None:
    registry = MetricsRegistry()
    for bad_label in ("user", "email", "repository", "owner", "token", "secret"):
        with pytest.raises(ValueError, match="Forbidden metric label"):
            registry.counter("bad_metric_total", "bad", (bad_label,))


def test_structured_logs_carry_request_id_and_redact_secrets(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("production", "INFO")
    logger = structlog.stdlib.get_logger("app.test_observability")
    req_id = uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=req_id)
    try:
        logger.info(
            "sensitive_operation",
            github_token="ghs_super_secret_token_value",
            groq_api_key="gsk_super_secret_key",
            nested={"authorization": "Bearer abc.def.ghi", "safe_id": "123"},
        )
    finally:
        structlog.contextvars.clear_contextvars()

    out = capsys.readouterr().out.strip()
    assert out
    assert "ghs_super_secret_token_value" not in out
    assert "gsk_super_secret_key" not in out
    assert "Bearer abc.def.ghi" not in out
    record = json.loads(out)
    assert record["request_id"] == req_id
    assert record["github_token"] == REDACTED_VALUE
    assert record["groq_api_key"] == REDACTED_VALUE
    assert record["nested"]["authorization"] == REDACTED_VALUE
    assert record["nested"]["safe_id"] == "123"

    # Also verify processor directly
    cleaned = redact_sensitive_fields(
        None,
        "info",
        {"webhook_secret": "whsec_12345", "task_id": "t-1"},
    )
    assert cleaned["webhook_secret"] == REDACTED_VALUE
    assert cleaned["task_id"] == "t-1"
