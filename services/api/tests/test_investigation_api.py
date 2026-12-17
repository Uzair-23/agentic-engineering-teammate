from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn

from app.api.deps import get_current_user
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import Artifact, Task, TaskStatus, User


class _FakeExecuteResult:
    def __init__(
        self,
        *,
        scalar: Any = None,
        scalars: list[Any] | None = None,
        rows: list[Any] | None = None,
    ) -> None:
        self._scalar = scalar
        self._scalars = scalars if scalars is not None else []
        self._rows = rows if rows is not None else []

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._scalar

    def scalars(self) -> _FakeExecuteResult:
        return self

    def all(self) -> list[Any]:
        return self._scalars if self._scalars else self._rows


class _InvestigationFakeSession:
    def __init__(
        self,
        *,
        tasks: list[Task] | None = None,
        run_rows: list[tuple[uuid.UUID, uuid.UUID]] | None = None,
        event_rows: list[tuple[uuid.UUID, dict[str, Any]]] | None = None,
        artifact: Artifact | None = None,
    ) -> None:
        self.tasks = tasks or []
        self.run_rows = run_rows or []
        self.event_rows = event_rows or []
        self.artifact = artifact

    async def execute(self, stmt: Any) -> _FakeExecuteResult:
        sql = str(stmt)
        if "SELECT count(*)" in sql:
            return _FakeExecuteResult(scalar=len(self.tasks))
        if "FROM artifacts" in sql:
            return _FakeExecuteResult(scalar=self.artifact)
        if "FROM task_runs" in sql:
            return _FakeExecuteResult(rows=self.run_rows)
        if "FROM agent_events" in sql:
            return _FakeExecuteResult(rows=self.event_rows)
        if "FROM tasks" in sql:
            if "WHERE tasks.id =" in sql:
                # Ownership query handles a single task lookup via list membership in test setup.
                task = self.tasks[0] if self.tasks else None
                return _FakeExecuteResult(scalar=task)
            return _FakeExecuteResult(scalars=self.tasks)
        return _FakeExecuteResult()


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://user:pass@localhost:5432/app"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


def _sample_report_payload(*, outcome: str = "investigated") -> dict[str, Any]:
    return {
        "outcome": outcome,
        "issue_summary": "Widget crashes when given empty input.",
        "expected_behavior": "Returns validation error cleanly.",
        "observed_behavior": "Raises ZeroDivisionError in compute_ratio.",
        "relevant_files": [
            {"path": "src/widget.py", "reason": "Contains compute_ratio implementation."}
        ],
        "evidence": [
            {
                "id": "ev-1",
                "path": "src/widget.py",
                "start_line": 10,
                "end_line": 15,
                "snippet": "def compute_ratio(a, b):\n    return a / b",
                "verified": True,
            },
            {
                "id": "ev-2",
                "path": "tests/test_widget.py",
                "start_line": 4,
                "end_line": 6,
                "snippet": "# unverified line",
                "verified": False,
            },
        ],
        "facts": [
            {
                "statement": "compute_ratio divides by b without checking b == 0.",
                "evidence_ids": ["ev-1"],
            }
        ],
        "hypotheses": [
            {
                "description": "Adding a zero-guard prevents the crash.",
                "evidence_ids": ["ev-1", "ev-2"],
                "confidence": 0.75,
            }
        ],
        "missing_information": ["Expected HTTP status code for zero denominator."],
        "recommended_next_step": "Wait for clarification on status code before coding.",
        "metadata": {
            "llm_calls": 2,
            "tokens": 1450,
            "model": "openai/gpt-oss-120b",
            "prompt_version": "investigation-v1",
            "commit_sha": "abc1234",
        },
    }


def _make_task(*, user_id: uuid.UUID, current_stage: str | None = "investigation_complete") -> Task:
    now = datetime.now(UTC)
    return Task(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        issue_number=42,
        issue_title="Crash on zero denominator",
        issue_url="https://github.com/acme/widget/issues/42",
        status=TaskStatus.ANALYZING,
        current_stage=current_stage,
        failure_reason=None,
        created_by=user_id,
        idempotency_key=f"key-{uuid.uuid4()}",
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_get_task_investigation_returns_validated_report() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user_id=user.id)
    run_id = uuid.uuid4()
    artifact = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="investigation_report",
        storage_key="db://artifacts/report.json",
        artifact_metadata=_sample_report_payload(),
        created_at=datetime.now(UTC),
    )
    session = _InvestigationFakeSession(tasks=[task], artifact=artifact)

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/investigation")

    assert res.status_code == 200
    body = res.json()
    assert body["outcome"] == "investigated"
    assert body["evidence"][0]["verified"] is True
    assert body["evidence"][1]["verified"] is False
    assert body["hypotheses"][0]["confidence"] == 0.75
    assert body["metadata"]["model"] == "openai/gpt-oss-120b"


@pytest.mark.asyncio
async def test_get_task_investigation_returns_404_when_missing_artifact() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user_id=user.id, current_stage="understand_issue")
    session = _InvestigationFakeSession(tasks=[task], artifact=None)

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/investigation")

    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "investigation_not_found"


@pytest.mark.asyncio
async def test_get_task_investigation_returns_404_for_unowned_or_absent_task() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    session = _InvestigationFakeSession(tasks=[], artifact=None)

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{uuid.uuid4()}/investigation")

    assert res.status_code == 404


@pytest.mark.asyncio
async def test_get_task_investigation_rejects_corrupt_artifact_payload() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user_id=user.id)
    artifact = Artifact(
        id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        artifact_type="investigation_report",
        storage_key="db://artifacts/bad.json",
        artifact_metadata={"outcome": "invalid_outcome"},
        created_at=datetime.now(UTC),
    )
    session = _InvestigationFakeSession(tasks=[task], artifact=artifact)

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/investigation")

    assert res.status_code == 500
    assert res.json()["detail"]["code"] == "invalid_investigation_report"


@pytest.mark.asyncio
async def test_get_and_list_tasks_include_current_stage_and_latest_run_summary() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task1 = _make_task(user_id=user.id, current_stage="investigation_complete")
    task2 = _make_task(user_id=user.id, current_stage="queued")
    latest_run = uuid.uuid4()
    older_run = uuid.uuid4()
    run2 = uuid.uuid4()

    session = _InvestigationFakeSession(
        tasks=[task1, task2],
        # Ordered newest first per task, matching query order
        run_rows=[(latest_run, task1.id), (older_run, task1.id), (run2, task2.id)],
        event_rows=[
            (latest_run, {"model": "openai/gpt-oss-120b", "total_tokens": 500}),
            (
                latest_run,
                {
                    "model": "openai/gpt-oss-120b",
                    "input_tokens": 600,
                    "output_tokens": 350,
                },
            ),
            # Superseded older run events should not be summed
            (older_run, {"model": "old-model", "total_tokens": 9999}),
        ],
    )

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        detail_res = await client.get(f"/api/v1/tasks/{task1.id}")
        list_res = await client.get("/api/v1/tasks")

    assert detail_res.status_code == 200
    detail_body = detail_res.json()
    assert detail_body["current_stage"] == "investigation_complete"
    assert detail_body["run_summary"] == {
        "llm_calls": 2,
        "tokens": 1450,
        "model": "openai/gpt-oss-120b",
    }

    assert list_res.status_code == 200
    items = list_res.json()["items"]
    assert len(items) == 2
    assert items[0]["run_summary"] == {
        "llm_calls": 2,
        "tokens": 1450,
        "model": "openai/gpt-oss-120b",
    }
    assert items[1]["current_stage"] == "queued"
    assert items[1]["run_summary"] == {
        "llm_calls": 0,
        "tokens": 0,
        "model": None,
    }
