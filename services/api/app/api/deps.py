from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, status
from github_client import GitHubClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.rate_limit import enforce_general_rate_limit
from app.db.session import get_db_session
from app.models import Repository, User, UserSession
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


_EVAL_SERVICE_EMAIL = "eval-service@local.invalid"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def is_eval_service_actor(request: Request) -> bool:
    """Return True when the current request authenticated via EVAL_SERVICE_TOKEN."""
    return getattr(request.state, "auth_actor_type", None) == "eval_service"


def ensure_eval_repo_allowed(
    request: Request,
    settings: Settings,
    repository: Repository,
) -> None:
    """Restrict eval service account to repositories configured in EVAL_ALLOWED_REPOS."""
    if not is_eval_service_actor(request):
        return
    full_name = f"{repository.owner}/{repository.name}".lower()
    allowed = {entry.lower() for entry in settings.EVAL_ALLOWED_REPOS}
    if full_name not in allowed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository not found",
        )


async def get_current_user(request: Request, session: DbSession) -> User:
    """Authenticate caller via EVAL_SERVICE_TOKEN, server-side session, or dev placeholder."""
    settings = get_settings(request)
    redis = getattr(request.app.state, "redis_client", None)

    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
        if (
            settings.ENVIRONMENT in {"development", "staging"}
            and settings.EVAL_SERVICE_TOKEN is not None
            and hmac.compare_digest(bearer_token, settings.EVAL_SERVICE_TOKEN.get_secret_value())
        ):
            eval_user = (
                await session.execute(select(User).where(User.email == _EVAL_SERVICE_EMAIL))
            ).scalar_one_or_none()
            if eval_user is None:
                eval_user = User(email=_EVAL_SERVICE_EMAIL, github_login="eval-service")
                session.add(eval_user)
                await session.flush()
            request.state.auth_actor_type = "eval_service"
            if redis is not None:
                await enforce_general_rate_limit(
                    request, redis, settings, user_id=str(eval_user.id)
                )
            return eval_user
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_token", "message": "Invalid bearer token."},
        )

    if settings.AUTH_MODE == "github":
        session_cookie = request.cookies.get(settings.session_cookie_name())
        if not session_cookie:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "session_required", "message": "Authentication required."},
            )
        now = datetime.now(UTC)
        session_row = (
            await session.execute(
                select(UserSession).where(UserSession.token_hash == _sha256_hex(session_cookie))
            )
        ).scalar_one_or_none()
        if session_row is None or session_row.revoked_at is not None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "session_revoked", "message": "Session is invalid or revoked."},
            )
        expires_at = (
            session_row.expires_at
            if session_row.expires_at.tzinfo is not None
            else session_row.expires_at.replace(tzinfo=UTC)
        )
        last_seen = (
            session_row.last_seen_at
            if session_row.last_seen_at.tzinfo is not None
            else session_row.last_seen_at.replace(tzinfo=UTC)
        )
        idle_expired = last_seen + timedelta(seconds=settings.SESSION_IDLE_TTL_SECONDS) <= now
        if expires_at <= now or idle_expired:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "session_expired", "message": "Session has expired."},
            )

        if request.method.upper() in _UNSAFE_METHODS:
            csrf_header = request.headers.get("x-csrf-token", "")
            if not csrf_header or not hmac.compare_digest(
                _sha256_hex(csrf_header), session_row.csrf_token_hash
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "csrf_token_mismatch", "message": "Invalid CSRF token."},
                )

        user = (
            await session.execute(select(User).where(User.id == session_row.user_id))
        ).scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "session_invalid", "message": "User no longer exists."},
            )
        session_row.last_seen_at = now
        request.state.auth_actor_type = "user"
        if redis is not None:
            await enforce_general_rate_limit(request, redis, settings, user_id=str(user.id))
        return user

    # AUTH_MODE == "dev" (refused outside development/test by Settings validator)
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
    request.state.auth_actor_type = "user"
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
AppSettings = Annotated[Settings, Depends(get_settings)]
RedisClient = Annotated[Redis, Depends(get_redis_client)]
TaskEnqueuerDep = Annotated[TaskEnqueuer, Depends(get_task_enqueuer)]
GitHubAppClient = Annotated[GitHubClient, Depends(get_github_client)]
OptionalGitHubAppClient = Annotated[GitHubClient | None, Depends(get_optional_github_client)]
