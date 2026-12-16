from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status
from github_client import GitHubClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.session import get_db_session
from app.models import User
from app.services.task_queue import TaskEnqueuer

DbSession = Annotated[AsyncSession, Depends(get_db_session)]


def get_settings(request: Request) -> Settings:
    """Return validated application settings from app state."""
    return cast(Settings, request.app.state.settings)


def get_redis_client(request: Request) -> Redis:
    """Return shared async Redis client from app state."""
    return cast(Redis, request.app.state.redis_client)


def get_task_enqueuer(request: Request) -> TaskEnqueuer:
    """Return the task queue publisher from app state."""
    return cast(TaskEnqueuer, request.app.state.task_enqueuer)


def require_github_enabled(
    settings: Annotated[Settings, Depends(get_settings)],
) -> Settings:
    """Guard GitHub integration endpoints behind GITHUB_INTEGRATION_ENABLED."""
    if not settings.GITHUB_INTEGRATION_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="GitHub integration is not enabled",
        )
    return settings


def get_optional_github_client(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> GitHubClient | None:
    """Return the GitHub App client when enabled, or None when disabled."""
    if not settings.GITHUB_INTEGRATION_ENABLED:
        return None
    client = getattr(request.app.state, "github_client", None)
    if not isinstance(client, GitHubClient):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub client is not initialized",
        )
    return client


def get_github_client(
    request: Request,
    _settings: Annotated[Settings, Depends(require_github_enabled)],
) -> GitHubClient:
    """Return the configured read-only GitHub App client."""
    client = getattr(request.app.state, "github_client", None)
    if not isinstance(client, GitHubClient):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="GitHub client is not initialized",
        )
    return client


# PHASE 1 PLACEHOLDER: Authentication is stubbed to the configured dev user for local
# Phase 1 development only. Replace this dependency with real GitHub/session auth in Phase 2.
async def get_current_user(request: Request, session: DbSession) -> User:
    """Return the Phase 1 placeholder dev user matching DEV_USER_EMAIL."""
    settings = get_settings(request)
    result = await session.execute(
        select(User).where(User.email == str(settings.DEV_USER_EMAIL)),
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Placeholder dev user is not seeded. "
                "Run `uv run python -m scripts.seed_dev_data` first."
            ),
        )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
AppSettings = Annotated[Settings, Depends(get_settings)]
RedisClient = Annotated[Redis, Depends(get_redis_client)]
TaskEnqueuerDep = Annotated[TaskEnqueuer, Depends(get_task_enqueuer)]
GitHubAppClient = Annotated[GitHubClient, Depends(get_github_client)]
OptionalGitHubAppClient = Annotated[GitHubClient | None, Depends(get_optional_github_client)]
