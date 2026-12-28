from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn

from app.api.deps import get_current_user, get_redis_client, get_task_enqueuer
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    DeadLetter,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    User,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        _ = ex
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def aclose(self) -> None:
        return None


class _FakeEnqueuer:
    def __init__(self) -> None:
        self.enqueued: list[tuple[uuid.UUID, uuid.UUID]] = []

    def enqueue_investigation(self, task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        self.enqueued.append((task_id, run_id))
        return f"run:{run_id}"

    def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        _ = (run_id, approval_id)
        return f"resume:{approval_id}"


class _ResultScalar:
    def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
        self._value = value
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value

    def first(self) -> Any:
        return self._value

    def scalars(self) -> _ResultScalar:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SharedStore:
    def __init__(self, *, user: User, repo: Repository, installation: GitHubInstallation) -> None:
        self.user = user
        self.repo = repo
        self.installation = installation
        self.tasks: list[Task] = []
        self.runs: list[TaskRun] = []
        self.events: list[AgentEvent] = []
        self.dead_letters: list[DeadLetter] = []
        self.lock = asyncio.Lock()


class _FakeAsyncSession:
    def __init__(self, store: _SharedStore, *, emulate_advisory_lock: bool = False) -> None:
        self.store = store
        self.bind = None
        self._emulate_advisory_lock = emulate_advisory_lock
        self._pending: list[Any] = []
        self._in_tx_lock = False

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        if self._emulate_advisory_lock:
            await self.store.lock.acquire()
            self._in_tx_lock = True
        try:
            yield
            for obj in self._pending:
                if isinstance(obj, Task):
                    self.store.tasks.append(obj)
                elif isinstance(obj, TaskRun):
                    self.store.runs.append(obj)
                elif isinstance(obj, AgentEvent):
                    self.store.events.append(obj)
            self._pending.clear()
        except Exception:
            self._pending.clear()
            raise
        finally:
            if self._in_tx_lock:
                self._in_tx_lock = False
                self.store.lock.release()

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
        self._pending.append(obj)

    async def flush(self) -> None:
        # Yield control so a racing coroutine without locking would interleave here.
        await asyncio.sleep(0.01)

    async def commit(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    async def rollback(self) -> None:
        self._pending.clear()

    async def execute(self, stmt: Any, _params: Any = None) -> _ResultScalar:
        sql_text = str(stmt)
        if "FROM dead_letters" in sql_text:
            if "count(" in sql_text.lower():
                return _ResultScalar(value=len(self.store.dead_letters))
            return _ResultScalar(rows=list(self.store.dead_letters))
        if "FROM agent_events" in sql_text:
            return _ResultScalar(rows=list(self.store.events))
        if "count(tasks.id)" in sql_text.lower():
            active = {
                TaskStatus.CREATED,
                TaskStatus.QUEUED,
                TaskStatus.ANALYZING,
                TaskStatus.AWAITING_PLAN_APPROVAL,
                TaskStatus.PLANNING_APPROVED,
                TaskStatus.CODING,
                TaskStatus.TESTING,
                TaskStatus.REVIEWING,
                TaskStatus.AWAITING_HUMAN_REVIEW,
                TaskStatus.CREATING_PR,
            }
            if "tasks.repository_id =" in sql_text:
                cnt = sum(
                    1
                    for t in self.store.tasks
                    if t.repository_id == self.store.repo.id and t.status in active
                )
                return _ResultScalar(value=cnt)
            cnt = sum(
                1
                for t in self.store.tasks
                if t.created_by == self.store.user.id and t.status in active
            )
            return _ResultScalar(value=cnt)
        if "FROM repositories" in sql_text:
            return _ResultScalar(value=(self.store.repo, self.store.installation))
        if "FROM tasks" in sql_text and "idempotency_key" in sql_text:
            params = stmt.compile().params
            idem_val = next(
                (v for k, v in params.items() if "idempotency_key" in k),
                None,
            )
            for task in self.store.tasks:
                if task.created_by == self.store.user.id and task.idempotency_key == idem_val:
                    return _ResultScalar(value=task)
            return _ResultScalar(value=None)
        return _ResultScalar(value=None)


def _make_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENVIRONMENT": "test",
        "LOG_LEVEL": "INFO",
        "DATABASE_URL": PostgresDsn("postgresql+asyncpg://postgres:postgres@localhost:5432/test"),
        "REDIS_URL": RedisDsn("redis://localhost:6379/0"),
        "CORS_ORIGINS": ["http://localhost:3000"],
        "DEV_USER_EMAIL": "dev@example.com",
        "GITHUB_INTEGRATION_ENABLED": False,
        "NEW_TASKS_ENABLED": True,
        "MAX_ACTIVE_TASKS_PER_USER": 2,
        "MAX_ACTIVE_TASKS_PER_REPOSITORY": 1,
        "USER_DAILY_TOKEN_LIMIT": None,
        "ADMIN_EMAILS": ["admin@example.com"],
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_store() -> _SharedStore:
    now = datetime.now(UTC)
    user = User(id=uuid.uuid4(), email="dev@example.com", created_at=now, updated_at=now)
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=123,
        account_login="octocat",
        account_type="User",
        created_at=now,
        updated_at=now,
    )
    repo = Repository(
        id=uuid.uuid4(),
        installation_id=inst.id,
        github_repo_id=456,
        owner="octocat",
        name="demo",
        default_branch="main",
        language="Python",
        is_private=False,
        size_kb=100,
        archived=False,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    return _SharedStore(user=user, repo=repo, installation=inst)


def _build_client(
    store: _SharedStore,
    settings: Settings,
    *,
    emulate_advisory_lock: bool = False,
) -> tuple[httpx.AsyncClient, _FakeEnqueuer]:
    app = create_app(settings=settings)
    enqueuer = _FakeEnqueuer()
    fake_redis = _FakeRedis()

    async def _db_override() -> AsyncIterator[_FakeAsyncSession]:
        yield _FakeAsyncSession(store, emulate_advisory_lock=emulate_advisory_lock)

    async def _user_override() -> User:
        return store.user

    async def _redis_override() -> _FakeRedis:
        return fake_redis

    app.dependency_overrides[get_db_session] = _db_override
    app.dependency_overrides[get_current_user] = _user_override
    app.dependency_overrides[get_redis_client] = _redis_override
    app.dependency_overrides[get_task_enqueuer] = lambda: enqueuer

    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver"), enqueuer


@pytest.mark.asyncio
async def test_maintenance_flag_blocks_new_tasks_but_allows_idempotent_replay() -> None:
    store = _make_store()
    now = datetime.now(UTC)
    existing = Task(
        id=uuid.uuid4(),
        repository_id=store.repo.id,
        issue_number=1,
        status=TaskStatus.QUEUED,
        current_stage="queued",
        created_by=store.user.id,
        idempotency_key="idem-existing",
        created_at=now,
        updated_at=now,
    )
    store.tasks.append(existing)

    client, _ = _build_client(store, _make_settings(NEW_TASKS_ENABLED=False))
    async with client:
        blocked = await client.post(
            "/api/v1/tasks",
            headers={"Idempotency-Key": "idem-new"},
            json={"repository_id": str(store.repo.id), "issue_number": 2},
        )
        assert blocked.status_code == 503
        assert blocked.json()["detail"]["code"] == "new_tasks_disabled"

        replay = await client.post(
            "/api/v1/tasks",
            headers={"Idempotency-Key": "idem-existing"},
            json={"repository_id": str(store.repo.id), "issue_number": 1},
        )
        assert replay.status_code == 200


@pytest.mark.asyncio
async def test_concurrency_limits_and_atomic_race_protection() -> None:
    store = _make_store()
    settings = _make_settings(MAX_ACTIVE_TASKS_PER_USER=2, MAX_ACTIVE_TASKS_PER_REPOSITORY=1)
    client, _ = _build_client(store, settings, emulate_advisory_lock=True)

    async with client:
        r1, r2 = await asyncio.gather(
            client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "race-1"},
                json={"repository_id": str(store.repo.id), "issue_number": 10},
            ),
            client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "race-2"},
                json={"repository_id": str(store.repo.id), "issue_number": 11},
            ),
        )
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [201, 429]
    rejected = r1 if r1.status_code == 429 else r2
    assert rejected.json()["detail"]["code"] == "repo_concurrency_limit_exceeded"


@pytest.mark.asyncio
async def test_user_concurrency_limit_and_daily_token_quota() -> None:
    store = _make_store()
    now = datetime.now(UTC)
    store.tasks.append(
        Task(
            id=uuid.uuid4(),
            repository_id=uuid.uuid4(),
            issue_number=1,
            status=TaskStatus.CODING,
            current_stage="coding",
            created_by=store.user.id,
            idempotency_key="other-repo-task",
            created_at=now,
            updated_at=now,
        )
    )
    settings = _make_settings(MAX_ACTIVE_TASKS_PER_USER=1, MAX_ACTIVE_TASKS_PER_REPOSITORY=2)
    client, _ = _build_client(store, settings)
    async with client:
        res = await client.post(
            "/api/v1/tasks",
            headers={"Idempotency-Key": "user-cap"},
            json={"repository_id": str(store.repo.id), "issue_number": 5},
        )
    assert res.status_code == 429
    assert res.json()["detail"]["code"] == "user_concurrency_limit_exceeded"

    # Now allow concurrency, but exceed USER_DAILY_TOKEN_LIMIT
    store.tasks.clear()
    store.events.append(
        AgentEvent(
            id=1,
            run_id=uuid.uuid4(),
            agent="llm_router",
            event_type="llm_call",
            payload={"total_tokens": 5000},
            created_at=now,
        )
    )
    token_settings = _make_settings(USER_DAILY_TOKEN_LIMIT=5000)
    token_client, _ = _build_client(store, token_settings)
    async with token_client:
        token_res = await token_client.post(
            "/api/v1/tasks",
            headers={"Idempotency-Key": "token-cap"},
            json={"repository_id": str(store.repo.id), "issue_number": 6},
        )
    assert token_res.status_code == 429
    assert token_res.json()["detail"]["code"] == "user_daily_token_limit_exceeded"


@pytest.mark.asyncio
async def test_admin_dead_letters_endpoint_enforces_allowlist() -> None:
    store = _make_store()
    now = datetime.now(UTC)
    store.dead_letters.append(
        DeadLetter(
            id=uuid.uuid4(),
            task_name="agent_worker.run_investigation",
            task_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            celery_task_id="celery-1",
            error_summary="RuntimeError: boom",
            attempts=4,
            payload={"task_id": "1"},
            created_at=now,
        )
    )

    non_admin_client, _ = _build_client(store, _make_settings(ADMIN_EMAILS=["admin@example.com"]))
    async with non_admin_client:
        forbidden = await non_admin_client.get("/api/v1/admin/dead-letters")
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"]["code"] == "admin_required"

    admin_client, _ = _build_client(
        store,
        _make_settings(ADMIN_EMAILS=["dev@example.com"]),
    )
    async with admin_client:
        allowed = await admin_client.get("/api/v1/admin/dead-letters")
        assert allowed.status_code == 200
        body = allowed.json()
        assert body["total"] == 1
        assert body["items"][0]["task_name"] == "agent_worker.run_investigation"
        assert body["items"][0]["attempts"] == 4
