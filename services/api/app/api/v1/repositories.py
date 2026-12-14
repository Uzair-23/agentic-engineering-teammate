from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession
from app.models import GitHubInstallation, Repository
from app.schemas import PaginatedResponse, RepositoryRead

router = APIRouter(tags=["repositories"])


@router.get("/repositories", response_model=PaginatedResponse[RepositoryRead])
async def list_repositories(
    current_user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[RepositoryRead]:
    """List repositories linked to the current user's GitHub installations."""
    base_filter = (
        (GitHubInstallation.user_id == current_user.id)
        & GitHubInstallation.deleted_at.is_(None)
        & Repository.is_active.is_(True)
    )

    total_stmt = (
        select(func.count())
        .select_from(Repository)
        .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
        .where(base_filter)
    )
    total = int((await session.execute(total_stmt)).scalar_one())

    items_stmt = (
        select(Repository)
        .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
        .where(base_filter)
        .order_by(Repository.owner.asc(), Repository.name.asc(), Repository.id.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(items_stmt)).scalars().all()
    return PaginatedResponse[RepositoryRead](
        items=[RepositoryRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
