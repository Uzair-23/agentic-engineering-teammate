from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import Settings, load_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application, validating settings at startup."""
    resolved_settings = settings if settings is not None else load_settings()

    app = FastAPI(
        title="Agentic Software Engineering Teammate API",
        version="0.1.0",
    )
    app.state.settings = resolved_settings

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health", tags=["health"])
    async def health() -> dict[str, str]:
        """Lightweight liveness check with no external service dependencies."""
        return {"status": "ok"}

    return app
