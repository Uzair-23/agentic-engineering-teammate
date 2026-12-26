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
from shared_schemas import FAILURE_REASON_CATALOG, FailureReason
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.main import create_app
from app.models import (
    AgentEvent,
    Approval,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    User,
)


def _get_test_database_url() -> str | None:
    return os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")


def _make_settings(
    dev_email: str,
    *,
    price_table: dict[str, dict[str, float]] | None = None,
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
        LLM_PRICE_TABLE=price_table or {},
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


def _build_app(factory: async_sessionmaker[AsyncSession], settings: Settings) -> FastAPI:
    app = create_app(settings=settings)
    app.state.db_session_factory = factory
    return app


@pytest.mark.asyncio
async def test_meta_failure_reasons_returns_full_catalog(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    app = _build_app(db_factory, _make_settings("meta@example.com"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get("/api/v1/meta/failure-reasons")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) == len(FAILURE_REASON_CATALOG)
        codes = {item["code"] for item in items}
        assert codes == {r.value for r in FailureReason}


@pytest.mark.asyncio
async def test_tasks_filters_cursor_pagination_and_dashboard_summary(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email = f"agg-{uuid.uuid4()}@example.com"
    now = datetime.now(UTC)

    async with db_factory() as session:
        user = User(email=email)
        session.add(user)
        await session.flush()

        inst = GitHubInstallation(
            user_id=user.id,
            installation_id=int(uuid.uuid4().int % 1_000_000_000),
            account_login="agg-org",
        )
        session.add(inst)
        await session.flush()

        py_repo = Repository(
            installation_id=inst.id,
            github_repo_id=int(uuid.uuid4().int % 1_000_000_000),
            owner="agg-org",
            name="py-app",
            language="Python",
            synced_at=now,
        )
        go_repo = Repository(
            installation_id=inst.id,
            github_repo_id=int(uuid.uuid4().int % 1_000_000_000),
            owner="agg-org",
            name="go-app",
            language="Go",
            synced_at=now,
        )
        session.add_all([py_repo, go_repo])
        await session.flush()

        # 1. Waiting for plan approval
        t1 = Task(
            repository_id=py_repo.id,
            issue_number=1,
            issue_title="Fix parser edge case",
            status=TaskStatus.AWAITING_PLAN_APPROVAL,
            current_stage="await_plan_approval",
            created_by=user.id,
            idempotency_key=f"k1-{uuid.uuid4()}",
            created_at=now - timedelta(days=2),
        )
        # 2. Completed with PR & approved plan
        t2 = Task(
            repository_id=py_repo.id,
            issue_number=2,
            issue_title="Add retry backoff",
            status=TaskStatus.COMPLETED,
            current_stage="completed",
            created_by=user.id,
            idempotency_key=f"k2-{uuid.uuid4()}",
            created_at=now - timedelta(days=1),
        )
        # 3. Failed
        t3 = Task(
            repository_id=py_repo.id,
            issue_number=3,
            issue_title="Broken test env",
            status=TaskStatus.FAILED,
            current_stage="TESTING",
            failure_reason=FailureReason.TEST_ENVIRONMENT_FAILURE.value,
            created_by=user.id,
            idempotency_key=f"k3-{uuid.uuid4()}",
            created_at=now - timedelta(hours=2),
        )
        session.add_all([t1, t2, t3])
        await session.flush()

        r1 = TaskRun(task_id=t1.id, status=TaskStatus.AWAITING_PLAN_APPROVAL)
        r2 = TaskRun(task_id=t2.id, status=TaskStatus.COMPLETED)
        r3 = TaskRun(task_id=t3.id, status=TaskStatus.FAILED)
        session.add_all([r1, r2, r3])
        await session.flush()

        session.add(
            Approval(
                run_id=r1.id,
                approval_type="plan",
                status="pending",
                expires_at=now + timedelta(hours=12),
            )
        )
        session.add(
            Approval(
                run_id=r2.id,
                approval_type="plan",
                status="applied",
                decision="approved",
                decided_by=user.id,
                decided_at=now - timedelta(hours=20),
            )
        )
        session.add(
            PullRequest(
                task_id=t2.id,
                run_id=r2.id,
                repository_id=py_repo.id,
                branch_name="agent/t2",
                base_sha="a" * 40,
                base_branch="main",
                pr_number=101,
                pr_url="https://github.com/agg-org/py-app/pull/101",
                pr_state="draft",
                publish_state="PR_CREATED",
            )
        )
        await session.commit()

    app = _build_app(db_factory, _make_settings(email))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Filter waiting_for_me
        w = await client.get("/api/v1/tasks", params={"status_group": "waiting_for_me"})
        assert w.status_code == 200
        assert w.json()["total"] == 1
        assert w.json()["items"][0]["id"] == str(t1.id)

        # Text search + cursor pagination
        p1 = await client.get("/api/v1/tasks", params={"limit": 2})
        assert p1.status_code == 200
        assert p1.json()["total"] == 3
        assert len(p1.json()["items"]) == 2
        nxt = p1.json()["next_cursor"]
        assert nxt is not None

        p2 = await client.get("/api/v1/tasks", params={"limit": 2, "cursor": nxt})
        assert p2.status_code == 200
        assert len(p2.json()["items"]) == 1
        assert p2.json()["next_cursor"] is None

        search = await client.get("/api/v1/tasks", params={"q": "parser"})
        assert search.status_code == 200
        assert search.json()["total"] == 1

        # Dashboard summary
        dash = await client.get("/api/v1/dashboard/summary")
        assert dash.status_code == 200
        d = dash.json()
        assert len(d["repositories"]) == 2
        by_name = {r["name"]: r for r in d["repositories"]}
        assert by_name["py-app"]["supported"] is True
        assert by_name["py-app"]["open_task_count"] == 1
        assert by_name["go-app"]["supported"] is False

        assert len(d["attention_tasks"]) == 1
        assert d["attention_tasks"][0]["attention_kind"] == "plan_approval"
        assert d["attention_tasks"][0]["expires_at"] is not None

        m = d["metrics_30d"]
        assert m["tasks_started"] == 3
        assert m["plans_approved"] == 1
        assert m["prs_created"] == 1
        assert m["tasks_completed"] == 1
        assert m["tasks_failed"] == 1
        assert m["failures_by_reason"] == [
            {"failure_reason": FailureReason.TEST_ENVIRONMENT_FAILURE.value, "count": 1}
        ]


@pytest.mark.asyncio
async def test_task_usage_and_24h_llm_usage_with_and_without_prices(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    email = f"usage-{uuid.uuid4()}@example.com"
    now = datetime.now(UTC)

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
            owner="u-org",
            name="u-repo",
        )
        session.add(repo)
        await session.flush()
        task = Task(
            repository_id=repo.id,
            issue_number=9,
            issue_title="Usage test",
            status=TaskStatus.COMPLETED,
            created_by=user.id,
            idempotency_key=f"u-{uuid.uuid4()}",
        )
        session.add(task)
        await session.flush()
        run = TaskRun(task_id=task.id, status=TaskStatus.COMPLETED)
        session.add(run)
        await session.flush()

        session.add_all(
            [
                AgentEvent(
                    task_id=task.id,
                    run_id=run.id,
                    agent="worker",
                    event_type="node_transition",
                    payload={"node": "investigate", "to_stage": "ANALYZING"},
                    created_at=now - timedelta(seconds=10),
                ),
                AgentEvent(
                    task_id=task.id,
                    run_id=run.id,
                    agent="llm_router",
                    event_type="llm_call",
                    payload={
                        "node": "investigate",
                        "model": "openai/gpt-oss-120b",
                        "input_tokens": 1000,
                        "output_tokens": 500,
                        "reasoning_tokens": 100,
                        "total_tokens": 1600,
                        "latency_ms": 400,
                    },
                    created_at=now - timedelta(seconds=8),
                ),
                AgentEvent(
                    task_id=task.id,
                    run_id=run.id,
                    agent="worker",
                    event_type="node_transition",
                    payload={"node": "create_plan", "to_stage": "PLANNING"},
                    created_at=now - timedelta(seconds=5),
                ),
            ]
        )
        await session.commit()

    # Without price table -> estimated_cost_usd must be null
    app_no_price = _build_app(db_factory, _make_settings(email, price_table={}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_price),
        base_url="http://testserver",
    ) as client:
        r = await client.get(f"/api/v1/tasks/{task.id}/usage")
        assert r.status_code == 200
        body = r.json()
        assert body["total_calls"] == 1
        assert body["input_tokens"] == 1000
        assert body["output_tokens"] == 500
        assert body["reasoning_tokens"] == 100
        assert body["estimated_cost_usd"] is None
        assert body["by_model"][0]["estimated_cost_usd"] is None
        assert body["stage_durations"][0]["stage"] == "ANALYZING"
        assert body["stage_durations"][0]["duration_ms"] == 5000

        u24 = await client.get("/api/v1/usage/llm")
        assert u24.status_code == 200
        u24_body = u24.json()
        assert u24_body["is_local_estimate"] is True
        assert u24_body["label"] == "local_estimate"
        assert u24_body["models"][0]["requests_24h"] == 1
        assert u24_body["models"][0]["limits"]["rpm"] == 30

    # With price table -> exact computed cost
    app_with_price = _build_app(
        db_factory,
        _make_settings(
            email,
            price_table={"openai/gpt-oss-120b": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}},
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_with_price),
        base_url="http://testserver",
    ) as client:
        r2 = await client.get(f"/api/v1/tasks/{task.id}/usage")
        assert r2.status_code == 200
        # 1000/1e6 * 1.0 + 500/1e6 * 2.0 = 0.001 + 0.001 = 0.002
        assert r2.json()["estimated_cost_usd"] == pytest.approx(0.002)
