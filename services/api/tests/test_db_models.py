from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends
from pydantic import PostgresDsn, RedisDsn
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
    User,
)

EXPECTED_TASK_STATUSES = {
    "CREATED",
    "QUEUED",
    "ANALYZING",
    "AWAITING_PLAN_APPROVAL",
    "PLANNING_APPROVED",
    "CODING",
    "TESTING",
    "REVIEWING",
    "AWAITING_HUMAN_REVIEW",
    "CREATING_PR",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
}


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL or DATABASE_URL must be set to run Postgres model tests"
        )
    if not url.startswith("postgresql+asyncpg://"):
        raise RuntimeError("TEST_DATABASE_URL / DATABASE_URL must use 'postgresql+asyncpg://'")
    return url


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(_get_test_database_url(), pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            outer_tx = await conn.begin()
            session = AsyncSession(
                bind=conn,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                yield session
            finally:
                await session.close()
                await outer_tx.rollback()
    finally:
        await engine.dispose()


async def _seed_user_and_repo(
    db_session: AsyncSession,
    *,
    email_prefix: str = "dev",
    installation_id: int | None = None,
) -> tuple[User, GitHubInstallation, Repository]:
    suffix = uuid.uuid4().hex[:8]
    user = User(email=f"{email_prefix}-{suffix}@example.com")
    db_session.add(user)
    await db_session.flush()

    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=installation_id or int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        permissions={"issues": "read", "contents": "read"},
    )
    db_session.add(installation)
    await db_session.flush()

    repo = Repository(
        installation_id=installation.id,
        owner="example-org",
        name=f"repo-{suffix}",
    )
    db_session.add(repo)
    await db_session.flush()
    return user, installation, repo


@pytest.mark.asyncio
async def test_create_task_and_related_entities(db_session: AsyncSession) -> None:
    user, installation, repo = await _seed_user_and_repo(db_session)

    installation_columns = set(GitHubInstallation.__table__.columns.keys())
    assert "access_token" not in installation_columns
    assert "token" not in installation_columns
    assert installation.permissions == {"issues": "read", "contents": "read"}

    task = Task(
        repository_id=repo.id,
        issue_number=42,
        status=TaskStatus.CREATED,
        current_stage="created",
        failure_reason=None,
        created_by=user.id,
        idempotency_key=f"issue-42-{uuid.uuid4().hex}",
    )
    db_session.add(task)
    await db_session.flush()

    run = TaskRun(task_id=task.id, status=TaskStatus.QUEUED)
    db_session.add(run)
    await db_session.flush()

    event = AgentEvent(
        run_id=run.id,
        agent="issue_understanding",
        event_type="task_queued",
        payload={"issue_number": 42},
    )
    approval = Approval(run_id=run.id, approval_type="plan", status="pending")
    artifact = Artifact(
        run_id=run.id,
        artifact_type="investigation_report",
        storage_key=f"runs/{run.id}/investigation.json",
        artifact_metadata={"bytes": 256},
    )
    tool_exec = ToolExecution(
        run_id=run.id,
        tool_name="read_file",
        input_summary={"path": "app/main.py"},
        status="succeeded",
        duration_ms=12,
    )
    db_session.add_all([event, approval, artifact, tool_exec])
    await db_session.flush()

    fetched = (await db_session.execute(select(Task).where(Task.id == task.id))).scalar_one()
    assert isinstance(fetched.id, uuid.UUID)
    assert fetched.status == TaskStatus.CREATED
    assert fetched.current_stage == "created"
    assert fetched.failure_reason is None
    assert fetched.created_at is not None
    assert fetched.updated_at is not None


@pytest.mark.asyncio
async def test_invalid_task_status_rejected(db_session: AsyncSession) -> None:
    assert {status.value for status in TaskStatus} == EXPECTED_TASK_STATUSES

    user, _installation, repo = await _seed_user_and_repo(db_session)

    with pytest.raises((LookupError, ValueError)):
        Task(
            repository_id=repo.id,
            issue_number=7,
            status="INVALID_STATUS",
            created_by=user.id,
            idempotency_key=f"invalid-{uuid.uuid4().hex}",
        )

    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(
                """
                INSERT INTO tasks (
                    id, repository_id, issue_number, status, created_by, idempotency_key
                )
                VALUES (
                    :id, :repository_id, :issue_number, :status, :created_by, :idempotency_key
                )
                """
            ),
            {
                "id": uuid.uuid4(),
                "repository_id": repo.id,
                "issue_number": 7,
                "status": "INVALID_STATUS",
                "created_by": user.id,
                "idempotency_key": f"raw-invalid-{uuid.uuid4().hex}",
            },
        )


@pytest.mark.asyncio
async def test_duplicate_idempotency_key_rejected_per_creator(
    db_session: AsyncSession,
) -> None:
    user_a, _inst_a, repo_a = await _seed_user_and_repo(db_session, email_prefix="user-a")
    user_b, _inst_b, repo_b = await _seed_user_and_repo(db_session, email_prefix="user-b")

    shared_key = f"idem-{uuid.uuid4().hex}"

    first = Task(
        repository_id=repo_a.id,
        issue_number=10,
        created_by=user_a.id,
        idempotency_key=shared_key,
    )
    db_session.add(first)
    await db_session.flush()

    same_key_other_user = Task(
        repository_id=repo_b.id,
        issue_number=10,
        created_by=user_b.id,
        idempotency_key=shared_key,
    )
    db_session.add(same_key_other_user)
    await db_session.flush()

    duplicate = Task(
        repository_id=repo_a.id,
        issue_number=11,
        created_by=user_a.id,
        idempotency_key=shared_key,
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.flush()

    assert "uq_tasks_created_by_idempotency_key" in str(exc_info.value)


@pytest.mark.asyncio
async def test_get_db_session_dependency_executes_query() -> None:
    settings = Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(_get_test_database_url()),
        REDIS_URL=RedisDsn("redis://localhost:6379/1"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )
    app = create_app(settings=settings)

    @app.get("/_test/db-ping")
    async def db_ping(
        session: Annotated[AsyncSession, Depends(get_db_session)],
    ) -> dict[str, int]:
        result = await session.execute(text("SELECT 1"))
        return {"ok": int(result.scalar_one())}

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/_test/db-ping")
        assert response.status_code == 200
        assert response.json() == {"ok": 1}
    finally:
        await app.state.db_engine.dispose()
