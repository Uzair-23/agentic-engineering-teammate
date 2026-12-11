from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn

from app.core.config import Settings
from app.main import create_app


def _make_settings() -> Settings:
    db_url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not db_url:
        raise RuntimeError("TEST_DATABASE_URL or DATABASE_URL must be set to run /ready tests")
    redis_url = os.environ.get("TEST_REDIS_URL") or os.environ.get("REDIS_URL")
    if not redis_url:
        raise RuntimeError("TEST_REDIS_URL or REDIS_URL must be set to run /ready tests")
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(db_url),
        REDIS_URL=RedisDsn(redis_url),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


@pytest.mark.asyncio
async def test_ready_returns_200_when_postgres_and_redis_healthy() -> None:
    app = create_app(settings=_make_settings())
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/ready")

        assert response.status_code == 200
        assert response.json() == {
            "status": "ready",
            "checks": {"postgres": "ok", "redis": "ok"},
        }
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_ready_returns_503_when_redis_fails() -> None:
    app = create_app(settings=_make_settings())
    failing_redis = MagicMock()
    failing_redis.ping = AsyncMock(side_effect=ConnectionError("redis://secret@host:6379 down"))
    original_redis = app.state.redis_client
    app.state.redis_client = failing_redis

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/ready")

        assert response.status_code == 503
        assert response.json() == {
            "status": "not_ready",
            "checks": {"postgres": "ok", "redis": "error"},
        }
    finally:
        await original_redis.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_ready_returns_503_when_postgres_fails() -> None:
    app = create_app(settings=_make_settings())
    failing_engine = MagicMock()
    failing_engine.connect.side_effect = TimeoutError("db timeout")
    original_engine = app.state.db_engine
    app.state.db_engine = failing_engine

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/ready")

        assert response.status_code == 503
        assert response.json() == {
            "status": "not_ready",
            "checks": {"postgres": "error", "redis": "ok"},
        }
    finally:
        await app.state.redis_client.aclose()
        await original_engine.dispose()
