from __future__ import annotations

import json
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from fastapi.responses import RedirectResponse
from github_client import (
    GitHubClientError,
    NotFound,
    PermissionDenied,
    RateLimited,
    Unauthorized,
    Upstream,
)
from github_client import GitHubInstallation as GitHubRemoteInstallation
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import (
    AppSettings,
    CurrentUser,
    DbSession,
    GitHubAppClient,
    RedisClient,
    require_github_enabled,
)
from app.models import GitHubInstallation, User
from app.schemas import GitHubInstallUrlResponse, GitHubSyncResponse
from app.services.audit import record_audit_log
from app.services.github_state import (
    INSTALL_STATE_TTL_SECONDS,
    InvalidInstallStateError,
    consume_install_state,
    issue_install_state,
)
from app.services.github_sync import sync_installation_repositories

router = APIRouter(
    prefix="/github",
    tags=["github"],
    dependencies=[Depends(require_github_enabled)],
)

logger = structlog.get_logger(__name__)


def _repositories_redirect_url(web_base_url: str, query: str) -> str:
    return f"{web_base_url.rstrip('/')}/repositories?{query}"


def _map_github_error_code(exc: GitHubClientError) -> str:
    if isinstance(exc, NotFound):
        return "installation_not_found"
    if isinstance(exc, RateLimited):
        return "github_rate_limited"
    if isinstance(exc, PermissionDenied):
        return "github_permission_denied"
    if isinstance(exc, Unauthorized):
        return "github_unauthorized"
    if isinstance(exc, Upstream):
        return "github_upstream_error"
    return "github_error"


def _apply_installation_metadata(
    installation: GitHubInstallation,
    remote: GitHubRemoteInstallation,
    *,
    user_id: UUID,
) -> None:
    installation.user_id = user_id
    installation.account_login = remote.account_login
    installation.account_type = remote.account_type
    installation.permissions = dict(remote.permissions)
    installation.suspended_at = remote.suspended_at
    installation.deleted_at = None


@router.get("/install-url", response_model=GitHubInstallUrlResponse)
async def get_github_install_url(
    current_user: CurrentUser,
    settings: AppSettings,
    redis_client: RedisClient,
) -> GitHubInstallUrlResponse:
    """Generate a single-use HMAC-signed GitHub App installation URL."""
    assert settings.STATE_SIGNING_SECRET is not None
    assert settings.GITHUB_APP_SLUG is not None

    state = await issue_install_state(
        redis_client,
        settings.STATE_SIGNING_SECRET,
        current_user.id,
    )
    install_url = (
        f"https://github.com/apps/{settings.GITHUB_APP_SLUG}/installations/new"
        f"?state={quote(state, safe='')}"
    )
    logger.info(
        "github_install_url_created",
        user_id=str(current_user.id),
        app_slug=settings.GITHUB_APP_SLUG,
    )
    return GitHubInstallUrlResponse(
        install_url=install_url,
        expires_in_seconds=INSTALL_STATE_TTL_SECONDS,
    )


@router.get("/callback")
async def github_install_callback(
    settings: AppSettings,
    redis_client: RedisClient,
    session: DbSession,
    github_client: GitHubAppClient,
    state: Annotated[str, Query(min_length=1)],
    installation_id: Annotated[int | None, Query()] = None,
    setup_action: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Handle the GitHub App installation callback, upsert installation, and sync repos."""
    # PHASE 1 AUTH PLACEHOLDER: User auth is still the Phase 1 DEV_USER_EMAIL stub in
    # app.api.deps.get_current_user, and the signed single-use state parameter is currently
    # the only binding between the GitHub installer and our User record.
    assert settings.STATE_SIGNING_SECRET is not None
    assert settings.WEB_BASE_URL is not None
    web_base_url = str(settings.WEB_BASE_URL)

    try:
        bound_user_id = await consume_install_state(
            redis_client,
            settings.STATE_SIGNING_SECRET,
            state,
        )
    except InvalidInstallStateError as exc:
        logger.warning("github_callback_invalid_state", reason=str(exc))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid, expired, or already used installation state",
        ) from exc

    if installation_id is None or installation_id < 1:
        error_code = (
            "installation_pending" if setup_action == "request" else "invalid_installation_id"
        )
        logger.warning(
            "github_installation_connect_failed",
            user_id=str(bound_user_id),
            setup_action=setup_action,
            error_code=error_code,
        )
        return RedirectResponse(
            url=_repositories_redirect_url(web_base_url, f"error={error_code}"),
            status_code=status.HTTP_302_FOUND,
        )

    user = (
        await session.execute(select(User).where(User.id == bound_user_id))
    ).scalar_one_or_none()
    if user is None:
        logger.warning(
            "github_installation_connect_failed",
            user_id=str(bound_user_id),
            github_installation_id=installation_id,
            error_code="user_not_found",
        )
        return RedirectResponse(
            url=_repositories_redirect_url(web_base_url, "error=user_not_found"),
            status_code=status.HTTP_302_FOUND,
        )

    if settings.AUTH_MODE == "github":
        raw_insts = await redis_client.get(f"user:installations:{user.id}")
        allowed_ids = set(json.loads(raw_insts)) if raw_insts is not None else set()
        if installation_id not in allowed_ids:
            await record_audit_log(
                session,
                actor_user_id=user.id,
                actor_type="user",
                action="installation_link",
                target_type="github_installation",
                target_id=str(installation_id),
                result="denied",
                metadata={"reason": "installation_not_accessible_to_user"},
            )
            await session.commit()
            return RedirectResponse(
                url=_repositories_redirect_url(web_base_url, "error=installation_not_authorized"),
                status_code=status.HTTP_302_FOUND,
            )

    try:
        remote_installation = await github_client.get_installation(installation_id)
    except GitHubClientError as exc:
        error_code = _map_github_error_code(exc)
        logger.warning(
            "github_installation_connect_failed",
            user_id=str(user.id),
            github_installation_id=installation_id,
            error_code=error_code,
            error_type=type(exc).__name__,
            status_code=exc.status_code,
        )
        return RedirectResponse(
            url=_repositories_redirect_url(web_base_url, f"error={error_code}"),
            status_code=status.HTTP_302_FOUND,
        )

    try:
        existing = (
            await session.execute(
                select(GitHubInstallation).where(
                    GitHubInstallation.installation_id == remote_installation.id,
                ),
            )
        ).scalar_one_or_none()

        if existing is not None and existing.user_id != user.id and existing.deleted_at is None:
            logger.warning(
                "github_installation_connect_failed",
                user_id=str(user.id),
                github_installation_id=remote_installation.id,
                error_code="installation_already_linked",
            )
            return RedirectResponse(
                url=_repositories_redirect_url(web_base_url, "error=installation_already_linked"),
                status_code=status.HTTP_302_FOUND,
            )

        if existing is None:
            installation = GitHubInstallation(
                user_id=user.id,
                installation_id=remote_installation.id,
            )
            session.add(installation)
        else:
            installation = existing

        _apply_installation_metadata(installation, remote_installation, user_id=user.id)
        await session.flush()

        sync_result = await sync_installation_repositories(
            session,
            github_client,
            installation,
            user_id=user.id,
        )
        await session.commit()
    except GitHubClientError as exc:
        await session.rollback()
        error_code = _map_github_error_code(exc)
        logger.warning(
            "github_installation_connect_failed",
            user_id=str(user.id),
            github_installation_id=remote_installation.id,
            error_code=error_code,
            error_type=type(exc).__name__,
            status_code=exc.status_code,
        )
        return RedirectResponse(
            url=_repositories_redirect_url(web_base_url, f"error={error_code}"),
            status_code=status.HTTP_302_FOUND,
        )
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.exception(
            "github_installation_connect_failed",
            user_id=str(user.id),
            github_installation_id=remote_installation.id,
            error_code="database_error",
            error_type=type(exc).__name__,
        )
        return RedirectResponse(
            url=_repositories_redirect_url(web_base_url, "error=database_error"),
            status_code=status.HTTP_302_FOUND,
        )

    logger.info(
        "github_installation_connected",
        user_id=str(user.id),
        installation_id=str(installation.id),
        github_installation_id=installation.installation_id,
        account_login=installation.account_login,
        setup_action=setup_action,
        synced_count=sync_result.synced_count,
        deactivated_count=sync_result.deactivated_count,
    )
    return RedirectResponse(
        url=_repositories_redirect_url(web_base_url, "connected=1"),
        status_code=status.HTTP_302_FOUND,
    )


@router.post("/installations/{id}/sync", response_model=GitHubSyncResponse)
async def sync_installation(
    installation_uuid: Annotated[UUID, Path(alias="id")],
    current_user: CurrentUser,
    session: DbSession,
    github_client: GitHubAppClient,
) -> GitHubSyncResponse:
    """Manually resync repositories for one of the current user's GitHub installations."""
    installation = (
        await session.execute(
            select(GitHubInstallation).where(
                GitHubInstallation.id == installation_uuid,
                GitHubInstallation.user_id == current_user.id,
                GitHubInstallation.deleted_at.is_(None),
            ),
        )
    ).scalar_one_or_none()
    if installation is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="GitHub installation not found",
        )

    try:
        remote_installation = await github_client.get_installation(installation.installation_id)
        _apply_installation_metadata(
            installation,
            remote_installation,
            user_id=current_user.id,
        )
        sync_result = await sync_installation_repositories(
            session,
            github_client,
            installation,
            user_id=current_user.id,
        )
        await session.commit()
    except NotFound as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="GitHub installation was not found on GitHub",
        ) from exc
    except RateLimited as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="GitHub rate limit exceeded during repository sync",
        ) from exc
    except GitHubClientError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to sync repositories from GitHub",
        ) from exc

    logger.info(
        "github_installation_synced",
        user_id=str(current_user.id),
        installation_id=str(installation.id),
        github_installation_id=installation.installation_id,
        synced_count=sync_result.synced_count,
        deactivated_count=sync_result.deactivated_count,
    )
    return GitHubSyncResponse(
        installation_id=installation.id,
        github_installation_id=installation.installation_id,
        synced_count=sync_result.synced_count,
        deactivated_count=sync_result.deactivated_count,
        synced_at=sync_result.synced_at,
    )
