from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog
from github_client import GitHubRepository, PaginatedRepositories
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GitHubInstallation, Repository

logger = structlog.get_logger(__name__)

_SYNC_PER_PAGE = 100


class GitHubRepoListClient(Protocol):
    """Minimal read-only GitHub client interface needed for repository sync."""

    async def list_installation_repositories(
        self,
        installation_id: int,
        *,
        page: int = 1,
        per_page: int = 30,
    ) -> PaginatedRepositories: ...


@dataclass(frozen=True)
class SyncResult:
    """Summary of an idempotent installation repository sync."""

    synced_count: int
    deactivated_count: int
    synced_at: datetime


async def _fetch_all_installation_repositories(
    github_client: GitHubRepoListClient,
    github_installation_id: int,
) -> dict[int, GitHubRepository]:
    fetched_by_id: dict[int, GitHubRepository] = {}
    page = 1
    while True:
        page_result = await github_client.list_installation_repositories(
            github_installation_id,
            page=page,
            per_page=_SYNC_PER_PAGE,
        )
        for gh_repo in page_result.items:
            fetched_by_id[gh_repo.id] = gh_repo
        if not page_result.has_next or not page_result.items:
            break
        page += 1
    return fetched_by_id


async def sync_installation_repositories(
    session: AsyncSession,
    github_client: GitHubRepoListClient,
    installation: GitHubInstallation,
    *,
    user_id: UUID | None = None,
) -> SyncResult:
    """Idempotently sync all repositories accessible to an installation."""
    actor_user_id = str(user_id or installation.user_id)
    logger.info(
        "github_sync_started",
        installation_id=str(installation.id),
        github_installation_id=installation.installation_id,
        user_id=actor_user_id,
    )

    try:
        fetched_by_id = await _fetch_all_installation_repositories(
            github_client,
            installation.installation_id,
        )
    except Exception as exc:
        logger.warning(
            "github_sync_failed",
            installation_id=str(installation.id),
            github_installation_id=installation.installation_id,
            user_id=actor_user_id,
            error_type=type(exc).__name__,
            status_code=getattr(exc, "status_code", None),
        )
        raise

    now = datetime.now(UTC)
    existing_rows = list(
        (
            await session.execute(
                select(Repository).where(Repository.installation_id == installation.id),
            )
        )
        .scalars()
        .all()
    )

    existing_by_gh_id = {row.github_repo_id: row for row in existing_rows}
    placeholder_by_name = {
        (row.owner, row.name): row for row in existing_rows if row.github_repo_id < 0
    }
    matched_row_ids: set[UUID] = set()

    for gh_repo in fetched_by_id.values():
        existing = existing_by_gh_id.get(gh_repo.id)
        if existing is None:
            existing = placeholder_by_name.get((gh_repo.owner, gh_repo.name))

        if existing is not None:
            matched_row_ids.add(existing.id)
            existing.github_repo_id = gh_repo.id
            existing.owner = gh_repo.owner
            existing.name = gh_repo.name
            existing.default_branch = gh_repo.default_branch
            existing.language = gh_repo.language
            existing.is_private = gh_repo.private
            existing.size_kb = gh_repo.size_kb
            existing.archived = gh_repo.archived
            existing.is_active = True
            existing.synced_at = now
        else:
            session.add(
                Repository(
                    installation_id=installation.id,
                    github_repo_id=gh_repo.id,
                    owner=gh_repo.owner,
                    name=gh_repo.name,
                    default_branch=gh_repo.default_branch,
                    language=gh_repo.language,
                    is_private=gh_repo.private,
                    size_kb=gh_repo.size_kb,
                    archived=gh_repo.archived,
                    is_active=True,
                    synced_at=now,
                )
            )

    deactivated_count = 0
    for row in existing_rows:
        if (
            row.id not in matched_row_ids
            and row.github_repo_id not in fetched_by_id
            and row.is_active
        ):
            row.is_active = False
            row.synced_at = now
            deactivated_count += 1

    await session.flush()

    synced_count = len(fetched_by_id)
    logger.info(
        "github_sync_completed",
        installation_id=str(installation.id),
        github_installation_id=installation.installation_id,
        user_id=actor_user_id,
        synced_count=synced_count,
        deactivated_count=deactivated_count,
    )
    return SyncResult(
        synced_count=synced_count,
        deactivated_count=deactivated_count,
        synced_at=now,
    )
