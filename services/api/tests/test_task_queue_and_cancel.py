from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import structlog
from pydantic import PostgresDsn, RedisDsn

from app.api.deps import get_current_user, get_redis_client, get_task_enqueuer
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
from app.services.task_queue import CeleryTaskEnqueuer, cancel_flag_key, derive_celery_task_id


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        self.store[key] = value
        self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def aclose(self) -> None:
        return None


class _FakeSession:
    def __init__(
        self,
        *,
        task: Task | None = None,
        run: TaskRun | None = None,
        repo_row: Any = None,
    ) -> None:
        self.task = task
        self.run = run
        self.repo_row = repo_row
        self.added: list[Any] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
        self.added.append(obj)
        if isinstance(obj, Task):
            self.task = obj
        elif isinstance(obj, TaskRun):
            self.run = obj

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, stmt: Any) -> Any:
        sql = str(stmt)

        class _Result:
            def __init__(self, scalar: Any = None, row: Any = None) -> None:
                self._scalar = scalar
                self._row = row

            def scalar_one_or_none(self) -> Any:
                return self._scalar

            def first(self) -> Any:
                return self._row

        if "FROM task_runs" in sql:
            return _Result(scalar=self.run)
        if "FROM tasks" in sql:
            if "WHERE tasks.idempotency_key" in sql or "tasks.idempotency_key =" in sql:
                return _Result(scalar=None)
            return _Result(scalar=self.task)
        if "FROM repositories" in sql:
            return _Result(row=self.repo_row)
        return _Result()


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://user:pass@localhost:5432/app"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


def test_derive_celery_task_id_from_run_id() -> None:
    run_id = uuid.UUID("11111111-2222-3333-4444-555555555555")
    assert derive_celery_task_id(run_id) == "run:11111111-2222-3333-4444-555555555555"


@pytest.mark.asyncio
async def test_celery_task_enqueuer_passes_run_derived_task_id() -> None:
    enqueuer = CeleryTaskEnqueuer("redis://localhost:6379/0")
    sent: list[dict[str, Any]] = []

    def _fake_send_task(name: str, *, args: list[str], task_id: str, retry: bool) -> None:
        sent.append({"name": name, "args": args, "task_id": task_id, "retry": retry})

    enqueuer._celery.send_task = _fake_send_task
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    try:
        celery_id = await enqueuer.enqueue_investigation(task_id, run_id)
    finally:
        enqueuer.close()

    assert celery_id == f"run:{run_id}"
    assert sent == [
        {
            "name": "agent_worker.run_investigation",
            "args": [str(task_id), str(run_id)],
            "task_id": f"run:{run_id}",
            "retry": False,
        }
    ]


@pytest.mark.asyncio
async def test_create_task_stays_created_and_logs_when_enqueue_fails() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    installation = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=42,
        permissions={"issues": "read"},
    )
    repo = Repository(
        id=uuid.uuid4(),
        installation_id=installation.id,
        github_repo_id=123,
        owner="acme",
        name="widget",
        is_active=True,
    )
    session = _FakeSession(repo_row=(repo, installation))

    class _FailingEnqueuer:
        async def enqueue_investigation(self, _task_id: uuid.UUID, _run_id: uuid.UUID) -> str:
            raise ConnectionError("Redis broker unavailable")

        async def enqueue_resume(self, _run_id: uuid.UUID, _approval_id: uuid.UUID) -> str:
            raise ConnectionError("Redis broker unavailable")

        def close(self) -> None:
            return None

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[get_task_enqueuer] = lambda: _FailingEnqueuer()
    transport = httpx.ASGITransport(app=app)

    try:
        with structlog.testing.capture_logs() as logs:
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                res = await client.post(
                    "/api/v1/tasks",
                    headers={"Idempotency-Key": "enqueue-fail-key"},
                    json={"repository_id": str(repo.id), "issue_number": 5},
                )

        assert res.status_code == 201
        body = res.json()
        assert body["status"] == TaskStatus.CREATED.value
        assert body["current_stage"] == "created"
        assert session.commits == 1
        assert session.run is not None
        assert session.run.status == TaskStatus.CREATED
        assert [e.event_type for e in session.added if isinstance(e, AgentEvent)] == [
            "task_created"
        ]
        fail_logs = [entry for entry in logs if entry.get("event") == "task_enqueue_failed"]
        assert len(fail_logs) == 1
        assert fail_logs[0]["error_type"] == "ConnectionError"
    finally:
        app.state.task_enqueuer.close()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_cancel_task_sets_flag_and_cancels_active_task() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=10,
        status=TaskStatus.ANALYZING,
        current_stage="investigating",
        failure_reason=None,
        created_by=user.id,
        idempotency_key="cancel-test",
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(
        id=run_id,
        task_id=task_id,
        status=TaskStatus.ANALYZING,
        created_at=now,
        updated_at=now,
    )
    session = _FakeSession(task=task, run=run)
    fake_redis = _FakeRedis()

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    app.dependency_overrides[get_redis_client] = lambda: fake_redis
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.post(f"/api/v1/tasks/{task_id}/cancel")

        assert res.status_code == 200
        body = res.json()
        assert body["status"] == TaskStatus.CANCELLED.value
        assert body["current_stage"] == "investigating"
        assert body["failure_reason"] == "cancelled_by_user"
        assert fake_redis.store[cancel_flag_key(task_id)] == "1"
        assert run.status == TaskStatus.CANCELLED
        assert run.completed_at is not None
        events = [e for e in session.added if isinstance(e, AgentEvent)]
        assert [e.event_type for e in events] == ["cancellation_requested"]
    finally:
        app.state.task_enqueuer.close()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
