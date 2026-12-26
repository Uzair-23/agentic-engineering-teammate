from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import PostgresDsn, RedisDsn
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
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


def _get_test_database_url() -> str | None:
    return os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")


class _FakePubSub:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for msg in messages or []:
            self._queue.put_nowait(msg)
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed.append(channel)

    async def aclose(self) -> None:
        self.closed = True

    async def get_message(
        self,
        *,
        ignore_subscribe_messages: bool = True,
        timeout: float = 1.0,
    ) -> dict[str, Any] | None:
        _ = ignore_subscribe_messages
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=min(timeout, 0.05))
        except TimeoutError:
            return None


class _FakeRedis:
    def __init__(self, pubsub_messages: list[dict[str, Any]] | None = None) -> None:
        self.counters: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []
        self.pubsubs: list[_FakePubSub] = []
        self._initial_messages = pubsub_messages or []

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def decr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) - 1
        return self.counters[key]

    async def expire(self, key: str, ttl: int) -> bool:
        _ = key, ttl
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.counters.pop(key, None) is not None else 0

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1

    def pubsub(self) -> _FakePubSub:
        ps = _FakePubSub(list(self._initial_messages))
        self.pubsubs.append(ps)
        return ps


def _make_settings(
    dev_email: str,
    *,
    heartbeat_seconds: int = 15,
    max_stream_seconds: int = 1800,
    max_concurrent: int = 5,
    overlap_window: int = 10,
) -> Settings:
    db_url = _get_test_database_url() or "postgresql+asyncpg://u:p@127.0.0.1:5432/db"
    redis_url = os.environ.get("TEST_REDIS_URL") or "redis://127.0.0.1:6379/0"
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(db_url),
        REDIS_URL=RedisDsn(redis_url),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL=dev_email,
        SSE_HEARTBEAT_SECONDS=heartbeat_seconds,
        SSE_MAX_STREAM_SECONDS=max_stream_seconds,
        SSE_MAX_CONCURRENT_STREAMS_PER_USER=max_concurrent,
        SSE_OVERLAP_WINDOW_SIZE=overlap_window,
    )


@pytest_asyncio.fixture
async def db_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    db_url = _get_test_database_url()
    if not db_url:
        pytest.skip("TEST_DATABASE_URL or DATABASE_URL is not set")
    engine = create_async_engine(db_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def _seed_task_with_events(
    factory: async_sessionmaker[AsyncSession],
    *,
    status_val: TaskStatus = TaskStatus.COMPLETED,
    stage: str | None = "completed",
    seq_values: list[int] | None = None,
) -> tuple[str, uuid.UUID, uuid.UUID, list[int]]:
    email = f"sse-{uuid.uuid4()}@example.com"
    async with factory() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()

        inst = GitHubInstallation(
            user_id=user.id,
            installation_id=int(uuid.uuid4().int % 1_000_000_000),
            account_login="sse-org",
            account_type="Organization",
        )
        session.add(inst)
        await session.flush()

        repo = Repository(
            installation_id=inst.id,
            github_repo_id=int(uuid.uuid4().int % 1_000_000_000),
            owner="sse-org",
            name="sse-repo",
            language="Python",
        )
        session.add(repo)
        await session.flush()

        task = Task(
            repository_id=repo.id,
            issue_number=42,
            issue_title="SSE test issue",
            status=status_val,
            current_stage=stage,
            created_by=user.id,
            idempotency_key=f"sse-{uuid.uuid4()}",
        )
        session.add(task)
        await session.flush()

        run = TaskRun(task_id=task.id, status=status_val)
        session.add(run)
        await session.flush()

        seqs: list[int] = []
        base_ts = datetime.now(UTC) - timedelta(seconds=10)
        for idx in range(3):
            kwargs: dict[str, Any] = {}
            if seq_values is not None:
                kwargs["seq"] = seq_values[idx]
            ev = AgentEvent(
                task_id=task.id,
                run_id=run.id,
                agent="worker",
                event_type=f"step_{idx + 1}",
                payload={"step": idx + 1, "token": "should-be-stripped"},
                created_at=base_ts + timedelta(seconds=idx),
                **kwargs,
            )
            session.add(ev)
            await session.flush()
            seqs.append(ev.seq)

        await session.commit()
        return email, user.id, task.id, seqs


def _build_stream_app(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    fake_redis: _FakeRedis,
) -> FastAPI:
    app = create_app(settings=settings)
    app.state.db_session_factory = factory
    app.state.redis_client = fake_redis
    return app


@pytest.mark.asyncio
async def test_sse_replay_last_event_id_and_terminal_end(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email, user_id, task_id, seqs = await _seed_task_with_events(
        db_factory, status_val=TaskStatus.COMPLETED
    )
    fake_redis = _FakeRedis()
    app = _build_stream_app(db_factory, _make_settings(email), fake_redis)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Full replay from 0
        resp = await client.get(f"/api/v1/tasks/{task_id}/stream")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        assert resp.headers["x-accel-buffering"] == "no"
        body = resp.text
        for s in seqs:
            assert f"id: {s}\n" in body
        assert "event: task_state\n" in body
        assert "event: end\n" in body
        assert "should-be-stripped" not in body

        # Resume with Last-Event-ID skipping first two events
        resumed = await client.get(
            f"/api/v1/tasks/{task_id}/stream",
            headers={"Last-Event-ID": str(seqs[1])},
        )
        assert resumed.status_code == 200
        assert f"id: {seqs[0]}\n" not in resumed.text
        assert f"id: {seqs[1]}\n" not in resumed.text
        assert f"id: {seqs[2]}\n" in resumed.text
        assert "event: end\n" in resumed.text

        # Slot was cleaned up
        assert fake_redis.counters.get(f"sse:active:{user_id}", 0) == 0
        assert all(ps.closed for ps in fake_redis.pubsubs)


@pytest.mark.asyncio
async def test_sse_events_catchup_endpoint_after_seq_and_limit(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email, _user_id, task_id, seqs = await _seed_task_with_events(
        db_factory, status_val=TaskStatus.ANALYZING, stage="ANALYZING"
    )
    app = _build_stream_app(db_factory, _make_settings(email), _FakeRedis())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(
            f"/api/v1/tasks/{task_id}/events",
            params={"after_seq": seqs[0], "limit": 1},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        assert len(data["items"]) == 1
        assert data["items"][0]["seq"] == seqs[1]


@pytest.mark.asyncio
async def test_sse_concurrent_limit_returns_429_and_cors_exposes_last_event_id(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email, user_id, task_id, _seqs = await _seed_task_with_events(
        db_factory, status_val=TaskStatus.ANALYZING, stage="ANALYZING"
    )
    fake_redis = _FakeRedis()
    fake_redis.counters[f"sse:active:{user_id}"] = 2
    app = _build_stream_app(
        db_factory,
        _make_settings(email, max_concurrent=2),
        fake_redis,
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(
            f"/api/v1/tasks/{task_id}/stream",
            headers={"Origin": "http://localhost:3000"},
        )
        assert resp.status_code == 429
        assert resp.headers.get("retry-after") == "5"
        assert "Last-Event-ID" in resp.headers.get("access-control-expose-headers", "")


@pytest.mark.asyncio
async def test_sse_heartbeat_and_max_lifetime_reconnect_hint(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email, _user_id, task_id, _seqs = await _seed_task_with_events(
        db_factory, status_val=TaskStatus.ANALYZING, stage="ANALYZING"
    )
    # 1s heartbeat, 2s max lifetime -> emits heartbeat then reconnect hint cleanly.
    app = _build_stream_app(
        db_factory,
        _make_settings(email, heartbeat_seconds=1, max_stream_seconds=2),
        _FakeRedis(),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(f"/api/v1/tasks/{task_id}/stream")
        assert resp.status_code == 200
        assert ": heartbeat\n\n" in resp.text
        assert "event: reconnect\n" in resp.text
        assert "retry: 1000\n" in resp.text


@pytest.mark.asyncio
async def test_sse_out_of_order_commits_caught_by_overlap_window(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Seed task with seq 100 and 102 (simulating 101 uncommitted at first),
    # then commit 101 while the stream is active and verify 101 is delivered without duplicates.
    email = f"ooo-{uuid.uuid4()}@example.com"
    async with db_factory() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()
        inst = GitHubInstallation(
            user_id=user.id,
            installation_id=int(uuid.uuid4().int % 1_000_000_000),
        )
        session.add(inst)
        await session.flush()
        repo = Repository(
            installation_id=inst.id,
            github_repo_id=int(uuid.uuid4().int % 1_000_000_000),
            owner="ooo-org",
            name="ooo-repo",
        )
        session.add(repo)
        await session.flush()
        task = Task(
            repository_id=repo.id,
            issue_number=7,
            issue_title="OOO commit test",
            status=TaskStatus.ANALYZING,
            current_stage="ANALYZING",
            created_by=user.id,
            idempotency_key=f"ooo-{uuid.uuid4()}",
        )
        session.add(task)
        await session.flush()
        run = TaskRun(task_id=task.id, status=TaskStatus.ANALYZING)
        session.add(run)
        await session.flush()

        ev_high = AgentEvent(
            task_id=task.id,
            run_id=run.id,
            seq=10_000_002,
            agent="worker",
            event_type="late_seq_high",
            payload={"n": 2},
        )
        session.add(ev_high)
        await session.commit()

    app = _build_stream_app(
        db_factory,
        _make_settings(email, heartbeat_seconds=1, max_stream_seconds=3, overlap_window=10),
        _FakeRedis(),
    )

    async def _commit_lower_seq_late() -> None:
        await asyncio.sleep(0.3)
        async with db_factory() as session:
            session.add(
                AgentEvent(
                    task_id=task.id,
                    run_id=run.id,
                    seq=10_000_001,
                    agent="worker",
                    event_type="out_of_order_low",
                    payload={"n": 1},
                )
            )
            await session.commit()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        writer = asyncio.create_task(_commit_lower_seq_late())
        resp = await client.get(
            f"/api/v1/tasks/{task.id}/stream",
            params={"after_seq": 10_000_000},
        )
        await writer

    assert resp.status_code == 200
    assert resp.text.count("event: late_seq_high\n") == 1
    assert resp.text.count("event: out_of_order_low\n") == 1
    assert "id: 10000001\n" in resp.text


@pytest.mark.asyncio
async def test_user_level_stream_emits_task_summary(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email, _user_id, task_id, _seqs = await _seed_task_with_events(
        db_factory, status_val=TaskStatus.AWAITING_PLAN_APPROVAL, stage="await_plan_approval"
    )
    app = _build_stream_app(
        db_factory,
        _make_settings(email, heartbeat_seconds=1, max_stream_seconds=1),
        _FakeRedis(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/api/v1/stream")
        assert resp.status_code == 200
        assert "event: task_summary\n" in resp.text
        assert str(task_id) in resp.text
        assert '"needs_attention":true' in resp.text
