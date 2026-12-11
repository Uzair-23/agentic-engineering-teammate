from __future__ import annotations

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn

from app.core.config import Settings
from app.main import create_app


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://appuser:pass@localhost:5432/teammate_test"),
        REDIS_URL=RedisDsn("redis://localhost:6379/1"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


@pytest.mark.asyncio
async def test_health_returns_200_without_external_dependencies() -> None:
    app = create_app(settings=_make_settings())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/health",
            headers={"Origin": "http://localhost:3000"},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"
