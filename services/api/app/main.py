from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

from app.api.health import router as health_router
from app.api.v1 import router as v1_router
from app.core.config import Settings, load_settings
from app.core.logging import configure_logging
from app.core.middleware import RequestIdMiddleware
from app.db.session import create_async_engine_from_settings, create_session_factory


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application, validating settings at startup."""
    resolved_settings = settings if settings is not None else load_settings()
    configure_logging(resolved_settings.ENVIRONMENT, resolved_settings.LOG_LEVEL)

    engine = create_async_engine_from_settings(resolved_settings)
    session_factory = create_session_factory(engine)
    redis_client: Redis = Redis.from_url(
        str(resolved_settings.REDIS_URL),
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await redis_client.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Agentic Software Engineering Teammate API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.db_engine = engine
    app.state.db_session_factory = session_factory
    app.state.redis_client = redis_client

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(RequestIdMiddleware)

    app.include_router(health_router)
    app.include_router(v1_router)

    return app
