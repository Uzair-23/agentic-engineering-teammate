from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentUser, DbSession
from app.models import (
    AgentEvent,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
)
from app.schemas import EventRead, PaginatedResponse, TaskCreate, TaskRead

router = APIRouter(prefix="/tasks", tags=["tasks"])


async def _get_owned_task(
    session: DbSession,
    task_id: UUID,
    user_id: UUID,
) -> Task:
    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.created_by == user_id),
        )
    ).scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found",
        )
    return task


@router.post("", response_model=TaskRead, status_code=status.HTTP_201_CREATED)
async def create_task(
    payload: TaskCreate,
    current_user: CurrentUser,
    session: DbSession,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> TaskRead:
    """Create a durable task, initial run, and task_created event idempotently."""
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required",
        )
    normalized_key = idempotency_key.strip()
    if len(normalized_key) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header must be 255 characters or fewer",
        )

    existing = (
        await session.execute(
            select(Task).where(
                Task.created_by == current_user.id,
                Task.idempotency_key == normalized_key,
            ),
        )
    ).scalar_one_or_none()
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return TaskRead.model_validate(existing)

    repository = (
        await session.execute(
            select(Repository)
            .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
            .where(
                Repository.id == payload.repository_id,
                GitHubInstallation.user_id == current_user.id,
            ),
        )
    ).scalar_one_or_none()
    if repository is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Repository not found",
        )

    task = Task(
        repository_id=repository.id,
        issue_number=payload.issue_number,
        status=TaskStatus.CREATED,
        current_stage="created",
        failure_reason=None,
        created_by=current_user.id,
        idempotency_key=normalized_key,
    )

    try:
        async with session.begin_nested():
            session.add(task)
            await session.flush()

            run = TaskRun(task_id=task.id, status=TaskStatus.CREATED)
            session.add(run)
            await session.flush()

            event = AgentEvent(
                run_id=run.id,
                agent="api",
                event_type="task_created",
                payload={
                    "task_id": str(task.id),
                    "repository_id": str(repository.id),
                    "issue_number": payload.issue_number,
                },
            )
            session.add(event)
            await session.flush()
    except IntegrityError:
        await session.rollback()
        raced_existing = (
            await session.execute(
                select(Task).where(
                    Task.created_by == current_user.id,
                    Task.idempotency_key == normalized_key,
                ),
            )
        ).scalar_one()
        response.status_code = status.HTTP_200_OK
        return TaskRead.model_validate(raced_existing)

    await session.commit()
    await session.refresh(task)
    response.status_code = status.HTTP_201_CREATED
    return TaskRead.model_validate(task)


@router.get("", response_model=PaginatedResponse[TaskRead])
async def list_tasks(
    current_user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[TaskRead]:
    """List tasks created by the current user, ordered newest first."""
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(Task).where(Task.created_by == current_user.id),
            )
        ).scalar_one()
    )

    rows = (
        (
            await session.execute(
                select(Task)
                .where(Task.created_by == current_user.id)
                .order_by(Task.created_at.desc(), Task.id.desc())
                .limit(limit)
                .offset(offset),
            )
        )
        .scalars()
        .all()
    )
    return PaginatedResponse[TaskRead](
        items=[TaskRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{task_id}", response_model=TaskRead)
async def get_task(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> TaskRead:
    """Return a single task owned by the current user."""
    task = await _get_owned_task(session, task_id, current_user.id)
    return TaskRead.model_validate(task)


@router.get("/{task_id}/events", response_model=PaginatedResponse[EventRead])
async def list_task_events(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[EventRead]:
    """Return chronological agent events for a task owned by the current user."""
    await _get_owned_task(session, task_id, current_user.id)

    total_stmt = (
        select(func.count())
        .select_from(AgentEvent)
        .join(TaskRun, AgentEvent.run_id == TaskRun.id)
        .where(TaskRun.task_id == task_id)
    )
    total = int((await session.execute(total_stmt)).scalar_one())

    events_stmt = (
        select(AgentEvent)
        .join(TaskRun, AgentEvent.run_id == TaskRun.id)
        .where(TaskRun.task_id == task_id)
        .order_by(AgentEvent.created_at.asc(), AgentEvent.id.asc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await session.execute(events_stmt)).scalars().all()
    return PaginatedResponse[EventRead](
        items=[EventRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )
