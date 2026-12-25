from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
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
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
    User,
    WebhookDelivery,
    WebhookDeliveryStatus,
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
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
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


def test_no_token_or_secret_columns_on_github_tables() -> None:
    forbidden_substrings = ("token", "secret", "private_key", "password")
    for model in (GitHubInstallation, Repository, WebhookDelivery, Task):
        for col in model.__table__.columns:
            lowered = col.name.lower()
            assert not any(part in lowered for part in forbidden_substrings), (
                f"Unexpected secret/token column {col.name!r} on {model.__tablename__!r}"
            )


@pytest.mark.asyncio
async def test_installation_unique_constraint_and_nullable_lifecycle_fields(
    db_session: AsyncSession,
) -> None:
    user = User(email=f"inst-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    await db_session.flush()

    shared_gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    now = datetime.now(UTC)
    first = GitHubInstallation(
        user_id=user.id,
        installation_id=shared_gh_inst_id,
        account_login="acme-org",
        account_type="Organization",
        permissions={"issues": "read", "contents": "read"},
        suspended_at=now,
        deleted_at=None,
    )
    db_session.add(first)
    await db_session.flush()

    assert first.account_login == "acme-org"
    assert first.account_type == "Organization"
    assert first.suspended_at is not None
    assert first.deleted_at is None

    duplicate = GitHubInstallation(
        user_id=user.id,
        installation_id=shared_gh_inst_id,
        permissions={"issues": "read"},
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.flush()

    assert "uq_github_installations_installation_id" in str(exc_info.value)


@pytest.mark.asyncio
async def test_repository_metadata_and_unique_installation_github_repo_id(
    db_session: AsyncSession,
) -> None:
    _user_a, inst_a, _repo_a = await _seed_user_and_repo(db_session, email_prefix="repo-a")
    _user_b, inst_b, _repo_b = await _seed_user_and_repo(db_session, email_prefix="repo-b")

    shared_repo_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_one = Repository(
        installation_id=inst_a.id,
        github_repo_id=shared_repo_id,
        owner="acme",
        name=f"svc-a-{uuid.uuid4().hex[:6]}",
        language="Python",
        is_private=True,
        size_kb=2048,
        archived=False,
        is_active=False,
        synced_at=datetime.now(UTC),
    )
    db_session.add(repo_one)
    await db_session.flush()

    assert repo_one.default_branch == "main"
    assert repo_one.is_private is True
    assert repo_one.size_kb == 2048
    assert repo_one.archived is False
    assert repo_one.is_active is False
    assert repo_one.synced_at is not None

    # Same github_repo_id under a different installation is permitted.
    other_inst_repo = Repository(
        installation_id=inst_b.id,
        github_repo_id=shared_repo_id,
        owner="acme",
        name=f"svc-b-{uuid.uuid4().hex[:6]}",
    )
    db_session.add(other_inst_repo)
    await db_session.flush()

    # Same (installation_id, github_repo_id) violates the unique constraint even with new name.
    duplicate_repo_id = Repository(
        installation_id=inst_a.id,
        github_repo_id=shared_repo_id,
        owner="acme",
        name=f"renamed-{uuid.uuid4().hex[:6]}",
    )
    db_session.add(duplicate_repo_id)
    with pytest.raises(IntegrityError) as exc_info:
        await db_session.flush()

    assert "uq_repositories_installation_github_repo_id" in str(exc_info.value)


@pytest.mark.asyncio
async def test_webhook_delivery_constraints_and_status_enum(
    db_session: AsyncSession,
) -> None:
    delivery_key = f"deliv-{uuid.uuid4().hex}"
    delivery = WebhookDelivery(
        delivery_id=delivery_key,
        event="issues",
        action="opened",
        installation_id=98765,
        status=WebhookDeliveryStatus.RECEIVED,
    )
    db_session.add(delivery)
    await db_session.flush()

    assert delivery.received_at is not None
    assert delivery.processed_at is None
    assert delivery.status == WebhookDeliveryStatus.RECEIVED
    assert delivery.error is None

    # Duplicate delivery_id violates uniqueness.
    duplicate = WebhookDelivery(
        delivery_id=delivery_key,
        event="issues",
        action="opened",
        installation_id=None,
        status=WebhookDeliveryStatus.IGNORED,
    )
    with pytest.raises(IntegrityError) as exc_info:
        async with db_session.begin_nested():
            db_session.add(duplicate)
            await db_session.flush()
    assert "uq_webhook_deliveries_delivery_id" in str(exc_info.value)

    # Invalid status rejected at ORM and SQL enum levels.
    with pytest.raises((LookupError, ValueError)):
        WebhookDelivery(
            delivery_id=f"bad-{uuid.uuid4().hex}",
            event="issues",
            status="unknown_status",
        )

    with pytest.raises(DBAPIError):
        await db_session.execute(
            text(
                """
                INSERT INTO webhook_deliveries (id, delivery_id, event, status)
                VALUES (:id, :delivery_id, :event, :status)
                """
            ),
            {
                "id": uuid.uuid4(),
                "delivery_id": f"raw-bad-{uuid.uuid4().hex}",
                "event": "issues",
                "status": "unknown_status",
            },
        )


@pytest.mark.asyncio
async def test_task_issue_metadata_and_issue_snapshot_artifact(
    db_session: AsyncSession,
) -> None:
    user, _installation, repo = await _seed_user_and_repo(db_session, email_prefix="task-issue")

    task = Task(
        repository_id=repo.id,
        issue_number=99,
        issue_title="Handle empty payload gracefully",
        issue_url="https://github.com/example-org/repo/issues/99",
        created_by=user.id,
        idempotency_key=f"issue-99-{uuid.uuid4().hex}",
    )
    db_session.add(task)
    await db_session.flush()

    run = TaskRun(task_id=task.id, status=TaskStatus.CREATED)
    db_session.add(run)
    await db_session.flush()

    snapshot = Artifact(
        run_id=run.id,
        artifact_type="issue_snapshot",
        storage_key=f"runs/{run.id}/issue_snapshot.json",
        artifact_metadata={"issue_number": 99},
    )
    db_session.add(snapshot)
    await db_session.flush()

    assert task.issue_title == "Handle empty payload gracefully"
    assert task.issue_url == "https://github.com/example-org/repo/issues/99"
    assert snapshot.artifact_type == "issue_snapshot"


@pytest.mark.asyncio
async def test_pull_request_table_constraints_and_approval_reconciliation(
    db_session: AsyncSession,
) -> None:
    user, _installation, repo = await _seed_user_and_repo(db_session, email_prefix="pr-db")
    task = Task(
        repository_id=repo.id,
        issue_number=101,
        created_by=user.id,
        idempotency_key=f"pr-db-{uuid.uuid4().hex}",
    )
    db_session.add(task)
    await db_session.flush()

    run = TaskRun(task_id=task.id, status=TaskStatus.AWAITING_HUMAN_REVIEW)
    db_session.add(run)
    await db_session.flush()

    diff_art = Artifact(
        run_id=run.id,
        artifact_type="code_diff",
        storage_key=f"db://runs/{run.id}/diff.json",
        artifact_metadata={"content_hash": "d" * 64},
    )
    ver_art = Artifact(
        run_id=run.id,
        artifact_type="verification_result",
        storage_key=f"db://runs/{run.id}/ver.json",
        artifact_metadata={"outcome": "ready_for_review"},
    )
    db_session.add_all([diff_art, ver_art])
    await db_session.flush()

    final_approval = Approval(
        run_id=run.id,
        approval_type="final_review",
        status="pending",
        diff_artifact_id=diff_art.id,
        verification_artifact_id=ver_art.id,
        diff_hash="d" * 64,
        verification_result_hash="e" * 64,
        base_sha="a" * 40,
    )
    db_session.add(final_approval)
    await db_session.flush()
    assert final_approval.diff_hash == "d" * 64

    pr = PullRequest(
        task_id=task.id,
        run_id=run.id,
        repository_id=repo.id,
        branch_name="agent/fix-101",
        base_sha="a" * 40,
        base_branch="main",
        publish_state="PENDING",
        last_error="err-" * 200,
    )
    db_session.add(pr)
    await db_session.flush()
    assert len(pr.last_error or "") == 500
    assert pr.attempts == 0
    assert pr.head_modified_externally is False

    # Unique constraint on task_id rejects a second pull_requests row for the same task.
    dup = PullRequest(
        task_id=task.id,
        run_id=run.id,
        repository_id=repo.id,
        branch_name="agent/fix-101-dup",
        base_sha="a" * 40,
        base_branch="main",
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(dup)
            await db_session.flush()

    # Check constraints reject invalid pr_state and publish_state.
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE pull_requests SET publish_state = 'INVALID' WHERE id = :id"),
                {"id": pr.id},
            )

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.execute(
                text("UPDATE pull_requests SET pr_state = 'invalid' WHERE id = :id"),
                {"id": pr.id},
            )
