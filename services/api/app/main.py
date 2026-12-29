from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from github_client import GitHubClient, GitHubClientConfig
from redis.asyncio import Redis

from app.api.health import router as health_router
from app.api.metrics import router as metrics_router
from app.api.v1 import router as v1_router
from app.core.config import Settings, load_settings
from app.core.logging import configure_logging
from app.core.middleware import (
    CSRFMiddleware,
    RequestIdMiddleware,
    RequestSizeLimitMiddleware,
)
from app.db.session import create_async_engine_from_settings, create_session_factory
from app.services.task_queue import CeleryTaskEnqueuer


def _build_github_client(settings: Settings) -> GitHubClient | None:
    if not settings.GITHUB_INTEGRATION_ENABLED:
        return None
    assert settings.GITHUB_APP_ID is not None
    assert settings.GITHUB_APP_PRIVATE_KEY_PATH is not None
    return GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            api_base_url=settings.GITHUB_API_BASE_URL,
        )
    )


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
    github_client = _build_github_client(resolved_settings)
    task_enqueuer = CeleryTaskEnqueuer(str(resolved_settings.REDIS_URL))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if github_client is not None:
                await github_client.aclose()
            task_enqueuer.close()
            await redis_client.aclose()
            await engine.dispose()

    is_dev = resolved_settings.ENVIRONMENT == "development"
    app = FastAPI(
        title="Agentic Software Engineering Teammate API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if is_dev else None,
        redoc_url="/redoc" if is_dev else None,
        openapi_url="/openapi.json" if is_dev else None,
    )

    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "detail": {
                    "code": "internal_error",
                    "message": "An internal server error occurred.",
                }
            },
        )

    app.state.settings = resolved_settings
    app.state.db_engine = engine
    app.state.db_session_factory = session_factory
    app.state.redis_client = redis_client
    app.state.github_client = github_client
    app.state.task_enqueuer = task_enqueuer

    allowed_csrf_origins = list(resolved_settings.CORS_ORIGINS)
    if resolved_settings.WEB_BASE_URL is not None:
        allowed_csrf_origins.append(str(resolved_settings.WEB_BASE_URL).rstrip("/"))

    app.add_middleware(
        CSRFMiddleware,
        allowed_origins=allowed_csrf_origins,
        session_cookie_name=resolved_settings.session_cookie_name(),
        csrf_cookie_name=resolved_settings.csrf_cookie_name(),
    )
    app.add_middleware(
        RequestSizeLimitMiddleware,
        max_bytes=resolved_settings.MAX_REQUEST_BODY_BYTES,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Last-Event-ID"],
    )
    app.add_middleware(RequestIdMiddleware)

    app.include_router(health_router)
    app.include_router(metrics_router)
    app.include_router(v1_router)

    return app
