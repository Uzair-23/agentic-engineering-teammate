from __future__ import annotations

import asyncio
from typing import cast

import structlog
from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

READINESS_TIMEOUT_SECONDS = 2.0

_LOGGER = structlog.stdlib.get_logger(__name__)

router = APIRouter(tags=["health"])


async def _check_postgres(engine: AsyncEngine) -> str:
    try:

        async def _ping_db() -> None:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))

        await asyncio.wait_for(_ping_db(), timeout=READINESS_TIMEOUT_SECONDS)
    except Exception as exc:
        _LOGGER.warning(
            "readiness_check_failed",
            dependency="postgres",
            error_type=type(exc).__name__,
        )
        return "error"
    return "ok"


async def _check_redis(redis_client: Redis) -> str:
    try:
        pong = await asyncio.wait_for(
            redis_client.ping(),
            timeout=READINESS_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        _LOGGER.warning(
            "readiness_check_failed",
            dependency="redis",
            error_type=type(exc).__name__,
        )
        return "error"
    return "ok" if pong else "error"


@router.get("/health")
async def health() -> dict[str, str]:
    """Lightweight liveness check with no external service dependencies."""
    return {"status": "ok"}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    """Readiness check verifying Postgres and Redis connectivity within short timeouts."""
    engine = cast(AsyncEngine, request.app.state.db_engine)
    redis_client = cast(Redis, request.app.state.redis_client)

    postgres_status, redis_status = await asyncio.gather(
        _check_postgres(engine),
        _check_redis(redis_client),
    )

    checks = {"postgres": postgres_status, "redis": redis_status}
    all_ok = postgres_status == "ok" and redis_status == "ok"
    return JSONResponse(
        status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ready" if all_ok else "not_ready",
            "checks": checks,
        },
    )
