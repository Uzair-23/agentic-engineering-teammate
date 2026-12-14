from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Annotated, Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from github_client import (
    GitHubClientError,
    NotFound,
    PermissionDenied,
    RateLimited,
)
from sqlalchemy import func, select

from app.api.deps import (
    AppSettings,
    CurrentUser,
    DbSession,
    GitHubAppClient,
    require_github_enabled,
)
from app.models import GitHubInstallation, Repository
from app.schemas import (
    PaginatedResponse,
    RepositoryIssueCommentRead,
    RepositoryIssueDetailRead,
    RepositoryIssueLabelRead,
    RepositoryIssueListResponse,
    RepositoryIssueSummaryRead,
    RepositoryRead,
)

router = APIRouter(tags=["repositories"])

_DEFAULT_RETRY_AFTER_SECONDS = 60


def _truncate_text(value: str, max_chars: int) -> tuple[str, bool]:
    if len(value) <= max_chars:
        return value, False
    return value[:max_chars], True


def _compute_retry_after_seconds(exc: RateLimited) -> int:
    if exc.retry_after_seconds is not None:
        return max(1, math.ceil(exc.retry_after_seconds))
    if exc.reset_at is not None:
        delta = (exc.reset_at - datetime.now(UTC)).total_seconds()
        return max(1, math.ceil(delta))
    return _DEFAULT_RETRY_AFTER_SECONDS


def _raise_http_for_github_error(exc: GitHubClientError) -> NoReturn:
    if isinstance(exc, NotFound):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Requested GitHub issue or repository was not found",
        ) from exc
    if isinstance(exc, RateLimited):
        retry_after = _compute_retry_after_seconds(exc)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="GitHub API rate limit exceeded; retry after the specified delay",
            headers={"Retry-After": str(retry_after)},
        ) from exc
    if isinstance(exc, PermissionDenied):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "GitHub App lacks permission to read issues for this repository. "
                "Grant 'Issues: Read' access on the GitHub App installation and retry."
            ),
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="GitHub upstream request failed",
    ) from exc


async def _get_owned_active_repository(
    session: DbSession,
    repository_id: UUID,
    user_id: UUID,
) -> tuple[Repository, GitHubInstallation]:
    row = (
        await session.execute(
            select(Repository, GitHubInstallation)
            .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
            .where(
                Repository.id == repository_id,
                Repository.is_active.is_(True),
                GitHubInstallation.user_id == user_id,
                GitHubInstallation.deleted_at.is_(None),
            ),
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository not found",
        )
    return row[0], row[1]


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


@router.get(
    "/repositories/{repository_id}/issues",
    response_model=RepositoryIssueListResponse,
    dependencies=[Depends(require_github_enabled)],
)
async def list_repository_issues(
    repository_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    github_client: GitHubAppClient,
    state: Annotated[Literal["open", "closed", "all"], Query()] = "open",
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 30,
) -> RepositoryIssueListResponse:
    """List issues for an active repository owned by the current user (excluding PRs)."""
    repo, installation = await _get_owned_active_repository(
        session,
        repository_id,
        current_user.id,
    )

    try:
        issue_page = await github_client.list_issues(
            installation.installation_id,
            repo.owner,
            repo.name,
            state=state,
            page=page,
            per_page=per_page,
        )
    except GitHubClientError as exc:
        _raise_http_for_github_error(exc)

    items = [
        RepositoryIssueSummaryRead(
            number=issue.number,
            title=issue.title,
            state=issue.state,
            labels=[
                RepositoryIssueLabelRead(name=label.name, color=label.color)
                for label in issue.labels
            ],
            author=issue.author_login,
            html_url=issue.html_url,
            updated_at=issue.updated_at,
            comments_count=issue.comments_count,
        )
        for issue in issue_page.items
    ]
    return RepositoryIssueListResponse(
        items=items,
        page=issue_page.page,
        per_page=issue_page.per_page,
        has_next=issue_page.has_next,
    )


@router.get(
    "/repositories/{repository_id}/issues/{number}",
    response_model=RepositoryIssueDetailRead,
    dependencies=[Depends(require_github_enabled)],
)
async def get_repository_issue_detail(
    repository_id: UUID,
    number: Annotated[int, Path(ge=1)],
    current_user: CurrentUser,
    session: DbSession,
    github_client: GitHubAppClient,
    settings: AppSettings,
) -> RepositoryIssueDetailRead:
    """Fetch a single issue and bounded comments for an active owned repository."""
    repo, installation = await _get_owned_active_repository(
        session,
        repository_id,
        current_user.id,
    )

    try:
        issue = await github_client.get_issue(
            installation.installation_id,
            repo.owner,
            repo.name,
            number,
        )
        raw_comments = await github_client.list_issue_comments(
            installation.installation_id,
            repo.owner,
            repo.name,
            number,
            max_comments=settings.ISSUE_MAX_COMMENTS,
        )
    except GitHubClientError as exc:
        _raise_http_for_github_error(exc)

    max_body_chars = settings.ISSUE_MAX_BODY_CHARS
    if issue.body is None:
        bounded_body: str | None = None
        body_truncated = False
    else:
        bounded_body, body_truncated = _truncate_text(issue.body, max_body_chars)

    comments: list[RepositoryIssueCommentRead] = []
    for comment in raw_comments[: settings.ISSUE_MAX_COMMENTS]:
        bounded_comment_body, comment_truncated = _truncate_text(comment.body, max_body_chars)
        comments.append(
            RepositoryIssueCommentRead(
                id=comment.id,
                author=comment.author_login,
                body=bounded_comment_body,
                truncated=comment_truncated,
                created_at=comment.created_at,
                updated_at=comment.updated_at,
            )
        )

    return RepositoryIssueDetailRead(
        number=issue.number,
        title=issue.title,
        body=bounded_body,
        body_truncated=body_truncated,
        state=issue.state,
        labels=[
            RepositoryIssueLabelRead(name=label.name, color=label.color) for label in issue.labels
        ],
        author=issue.author_login,
        url=issue.html_url,
        updated_at=issue.updated_at,
        comments_count=issue.comments_count,
        comments_truncated=issue.comments_count > len(comments),
        comments=comments,
    )
