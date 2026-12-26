from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from shared_schemas import FailureReason
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import GitHubInstallation, Repository, Task, TaskStatus, User
from scripts.seed_demo_tasks import clean_demo_tasks, seed_demo_tasks


def _get_test_database_url() -> str | None:
    return os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    db_url = _get_test_database_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL or DATABASE_URL is not set")
    engine = create_async_engine(db_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("env", ["production", "staging", "test"])
async def test_seed_demo_tasks_refuses_non_development(env: str) -> None:
    with pytest.raises(RuntimeError, match="refuses to run"):
        await seed_demo_tasks(
            None,  # type: ignore[arg-type]
            environment=env,
            dev_user_email="dev-user@example.com",
        )
    with pytest.raises(RuntimeError, match="refuses to run"):
        await clean_demo_tasks(None, environment=env)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_seed_demo_tasks_and_clean_preserves_real_rows(db_session: AsyncSession) -> None:
    real_email = f"real-{uuid.uuid4()}@example.com"
    user = User(email=real_email)
    db_session.add(user)
    await db_session.flush()
    inst = GitHubInstallation(
        user_id=user.id,
        installation_id=int(uuid.uuid4().int % 1_000_000_000),
    )
    db_session.add(inst)
    await db_session.flush()
    real_repo = Repository(
        installation_id=inst.id,
        github_repo_id=int(uuid.uuid4().int % 1_000_000_000),
        owner="real-org",
        name="real-repo",
    )
    db_session.add(real_repo)
    await db_session.flush()
    real_task = Task(
        repository_id=real_repo.id,
        issue_number=1,
        issue_title="Real user task",
        status=TaskStatus.QUEUED,
        created_by=user.id,
        idempotency_key=f"real-{uuid.uuid4()}",
        is_demo=False,
    )
    db_session.add(real_task)
    await db_session.commit()

    try:
        res = await seed_demo_tasks(
            db_session,
            environment="development",
            dev_user_email=real_email,
        )
        assert res.tasks_created >= len(FailureReason) + 20

        failed_reasons = set(
            (
                await db_session.execute(
                    select(Task.failure_reason).where(
                        Task.is_demo.is_(True),
                        Task.status == TaskStatus.FAILED,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert failed_reasons == {r.value for r in FailureReason}

        cleaned = await clean_demo_tasks(db_session, environment="development")
        assert cleaned.tasks_deleted == res.tasks_created

        remaining_demo = int(
            (
                await db_session.execute(
                    select(func.count()).select_from(Task).where(Task.is_demo.is_(True))
                )
            ).scalar_one()
        )
        assert remaining_demo == 0

        still_there = (
            await db_session.execute(select(Task).where(Task.id == real_task.id))
        ).scalar_one_or_none()
        assert still_there is not None
    finally:
        await clean_demo_tasks(db_session, environment="development")
        await db_session.delete(user)
        await db_session.commit()
