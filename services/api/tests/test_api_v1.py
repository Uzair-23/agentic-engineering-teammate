from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import PostgresDsn, RedisDsn
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import get_task_enqueuer
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    User,
)
from app.services.task_queue import derive_celery_task_id
from scripts.seed_dev_data import seed_dev_data


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL or DATABASE_URL must be set to run API v1 tests",
        )
    return url


def _make_settings(dev_email: str) -> Settings:
    redis_url = (
        os.environ.get("TEST_REDIS_URL")
        or os.environ.get("REDIS_URL")
        or "redis://127.0.0.1:6380/0"
    )
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(_get_test_database_url()),
        REDIS_URL=RedisDsn(redis_url),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL=dev_email,
    )


@pytest_asyncio.fixture
async def api_session() -> AsyncIterator[AsyncSession]:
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


def _build_test_app(session: AsyncSession, dev_email: str) -> FastAPI:
    app = create_app(settings=_make_settings(dev_email))

    async def _override_db_session() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = _override_db_session
    return app


async def _seed_user_repo(
    session: AsyncSession,
    email: str,
    repo_count: int = 1,
) -> tuple[User, GitHubInstallation, list[Repository]]:
    user = User(email=email)
    session.add(user)
    await session.flush()

    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        permissions={"issues": "read"},
    )
    session.add(installation)
    await session.flush()

    repos: list[Repository] = []
    for index in range(repo_count):
        repo = Repository(
            installation_id=installation.id,
            github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
            owner="org",
            name=f"repo-{index}-{uuid.uuid4().hex[:6]}",
        )
        session.add(repo)
        repos.append(repo)
    await session.flush()
    return user, installation, repos


@pytest.mark.asyncio
async def test_get_me_returns_dev_user_and_401_when_unseeded(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    app = _build_test_app(api_session, dev_email)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            unseeded_res = await client.get("/api/v1/me")
            assert unseeded_res.status_code == 401

            user, _inst, _repos = await _seed_user_repo(api_session, dev_email)
            seeded_res = await client.get("/api/v1/me")
            assert seeded_res.status_code == 200
            body = seeded_res.json()
            assert body["id"] == str(user.id)
            assert body["email"] == dev_email
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_get_repositories_returns_paginated_user_repos(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    other_email = f"other-{uuid.uuid4().hex[:8]}@example.com"
    _user, _inst, dev_repos = await _seed_user_repo(api_session, dev_email, repo_count=3)
    await _seed_user_repo(api_session, other_email, repo_count=1)

    app = _build_test_app(api_session, dev_email)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/api/v1/repositories", params={"limit": 2, "offset": 1})

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 3
        assert body["limit"] == 2
        assert body["offset"] == 1
        assert [item["id"] for item in body["items"]] == [
            str(dev_repos[1].id),
            str(dev_repos[2].id),
        ]
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_create_task_requires_idempotency_key_header(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    _user, _inst, repos = await _seed_user_repo(api_session, dev_email)
    app = _build_test_app(api_session, dev_email)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            missing_res = await client.post(
                "/api/v1/tasks",
                json={"repository_id": str(repos[0].id), "issue_number": 12},
            )
            blank_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "   "},
                json={"repository_id": str(repos[0].id), "issue_number": 12},
            )

        assert missing_res.status_code == 400
        assert blank_res.status_code == 400
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_create_task_unknown_repository_returns_404(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    other_email = f"other-{uuid.uuid4().hex[:8]}@example.com"
    await _seed_user_repo(api_session, dev_email)
    _other, _other_inst, other_repos = await _seed_user_repo(api_session, other_email)

    app = _build_test_app(api_session, dev_email)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            unknown_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "k-unknown"},
                json={"repository_id": str(uuid.uuid4()), "issue_number": 5},
            )
            foreign_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "k-foreign"},
                json={"repository_id": str(other_repos[0].id), "issue_number": 5},
            )

        assert unknown_res.status_code == 404
        assert foreign_res.status_code == 404
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


class _FakeEnqueuer:
    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def enqueue_investigation(self, task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        self.calls.append((task_id, run_id))
        return derive_celery_task_id(run_id)

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        return f"resume:{approval_id}:{run_id}"

    def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_create_task_creates_run_event_and_replays_idempotently(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    user, _inst, repos = await _seed_user_repo(api_session, dev_email)
    app = _build_test_app(api_session, dev_email)
    enqueuer = _FakeEnqueuer()
    app.dependency_overrides[get_task_enqueuer] = lambda: enqueuer
    transport = httpx.ASGITransport(app=app)
    idem_key = f"idem-{uuid.uuid4().hex}"
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": idem_key},
                json={"repository_id": str(repos[0].id), "issue_number": 99},
            )
            replay_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": idem_key},
                json={"repository_id": str(repos[0].id), "issue_number": 99},
            )

        assert first_res.status_code == 201
        assert replay_res.status_code == 200
        created_body = first_res.json()
        assert replay_res.json() == created_body
        assert created_body["status"] == TaskStatus.QUEUED.value
        assert created_body["current_stage"] == "queued"
        assert created_body["failure_reason"] is None
        assert created_body["created_by"] == str(user.id)
        assert created_body["idempotency_key"] == idem_key

        task_uuid = uuid.UUID(created_body["id"])
        task_count = int(
            (
                await api_session.execute(
                    select(func.count()).select_from(Task).where(Task.id == task_uuid),
                )
            ).scalar_one()
        )
        run = (
            await api_session.execute(select(TaskRun).where(TaskRun.task_id == task_uuid))
        ).scalar_one()
        events = (
            (
                await api_session.execute(
                    select(AgentEvent)
                    .where(AgentEvent.run_id == run.id)
                    .order_by(AgentEvent.created_at.asc()),
                )
            )
            .scalars()
            .all()
        )
        assert task_count == 1
        assert run.status == TaskStatus.QUEUED
        assert len(enqueuer.calls) == 1
        assert enqueuer.calls[0] == (task_uuid, run.id)
        assert [event.event_type for event in events] == ["task_created", "task_queued"]
    finally:
        app.state.task_enqueuer.close()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_list_tasks_and_get_task_detail_and_events(
    api_session: AsyncSession,
) -> None:
    dev_email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    other_email = f"other-{uuid.uuid4().hex[:8]}@example.com"
    user, _inst, repos = await _seed_user_repo(api_session, dev_email)
    other_user, _o_inst, other_repos = await _seed_user_repo(api_session, other_email)

    t0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    tasks: list[Task] = []
    for idx in range(3):
        task = Task(
            repository_id=repos[0].id,
            issue_number=idx + 1,
            status=TaskStatus.CREATED,
            created_by=user.id,
            idempotency_key=f"list-key-{idx}-{uuid.uuid4().hex}",
            created_at=t0 + timedelta(minutes=idx),
            updated_at=t0 + timedelta(minutes=idx),
        )
        api_session.add(task)
        tasks.append(task)

    foreign_task = Task(
        repository_id=other_repos[0].id,
        issue_number=999,
        status=TaskStatus.CREATED,
        created_by=other_user.id,
        idempotency_key=f"foreign-{uuid.uuid4().hex}",
    )
    api_session.add(foreign_task)
    await api_session.flush()

    run = TaskRun(task_id=tasks[1].id, status=TaskStatus.CREATED)
    api_session.add(run)
    await api_session.flush()
    api_session.add_all(
        [
            AgentEvent(
                run_id=run.id,
                agent="api",
                event_type="task_created",
                payload={"step": 1},
                created_at=t0,
            ),
            AgentEvent(
                run_id=run.id,
                agent="investigator",
                event_type="investigation_started",
                payload={"step": 2},
                created_at=t0 + timedelta(seconds=5),
            ),
        ]
    )
    await api_session.flush()

    app = _build_test_app(api_session, dev_email)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            list_res = await client.get("/api/v1/tasks", params={"limit": 2, "offset": 0})
            page2_res = await client.get("/api/v1/tasks", params={"limit": 2, "offset": 2})
            detail_res = await client.get(f"/api/v1/tasks/{tasks[1].id}")
            missing_detail_res = await client.get(f"/api/v1/tasks/{uuid.uuid4()}")
            foreign_detail_res = await client.get(f"/api/v1/tasks/{foreign_task.id}")
            events_res = await client.get(f"/api/v1/tasks/{tasks[1].id}/events")
            missing_events_res = await client.get(f"/api/v1/tasks/{uuid.uuid4()}/events")

        assert list_res.status_code == 200
        list_body = list_res.json()
        assert list_body["total"] == 3
        assert [item["id"] for item in list_body["items"]] == [
            str(tasks[2].id),
            str(tasks[1].id),
        ]

        assert page2_res.status_code == 200
        assert [item["id"] for item in page2_res.json()["items"]] == [str(tasks[0].id)]

        assert detail_res.status_code == 200
        assert detail_res.json()["id"] == str(tasks[1].id)
        assert missing_detail_res.status_code == 404
        assert foreign_detail_res.status_code == 404

        assert events_res.status_code == 200
        events_body = events_res.json()
        assert events_body["total"] == 2
        assert [ev["event_type"] for ev in events_body["items"]] == [
            "task_created",
            "investigation_started",
        ]
        assert missing_events_res.status_code == 404
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_seed_dev_data_is_idempotent(api_session: AsyncSession) -> None:
    dev_email = f"seed-{uuid.uuid4().hex[:8]}@example.com"
    installation_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")

    first = await seed_dev_data(api_session, dev_email, dev_installation_id=installation_id)
    second = await seed_dev_data(api_session, dev_email, dev_installation_id=installation_id)

    assert first == second
    repo_count = int(
        (
            await api_session.execute(
                select(func.count())
                .select_from(Repository)
                .where(Repository.installation_id == first.installation_id),
            )
        ).scalar_one()
    )
    assert repo_count == 1
