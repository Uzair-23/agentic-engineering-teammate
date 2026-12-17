from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn

from app.api.deps import get_current_user
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import Artifact, Task, TaskStatus, ToolExecution, User


class _FakeResult:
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

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return self._scalars if self._scalars else self._rows


class _CodingApiFakeSession:
    def __init__(
        self,
        *,
        task: Task,
        run_id: uuid.UUID,
        diff_artifact: Artifact | None = None,
        checks_artifact: Artifact | None = None,
        executions: list[ToolExecution] | None = None,
        lifecycle_timestamps: list[tuple[uuid.UUID, datetime]] | None = None,
    ) -> None:
        self.task = task
        self.run_id = run_id
        self.diff_artifact = diff_artifact
        self.checks_artifact = checks_artifact
        self.executions = executions or []
        self.lifecycle_timestamps = lifecycle_timestamps or []

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = stmt.compile()
        sql = str(compiled)
        params = dict(compiled.params)

        if "FROM tasks" in sql:
            if "SELECT count(*)" in sql:
                return _FakeResult(scalar=1)
            if "WHERE tasks.id =" in sql:
                param_values = set(params.values())
                match = self.task.id in param_values and self.task.created_by in param_values
                return _FakeResult(scalar=self.task if match else None)
            return _FakeResult(scalars=[self.task])

        if "FROM task_runs" in sql:
            return _FakeResult(rows=[(self.run_id, self.task.id)])

        if "FROM agent_events" in sql:
            if "llm_call" in str(params.values()):
                return _FakeResult(rows=[])
            return _FakeResult(rows=self.lifecycle_timestamps)

        if "FROM artifacts" in sql:
            if "SELECT artifacts.run_id, artifacts.artifact_type" in sql:
                rows: list[Any] = []
                if self.diff_artifact is not None:
                    rows.append(
                        (
                            self.diff_artifact.run_id,
                            "code_diff",
                            self.diff_artifact.artifact_metadata,
                        )
                    )
                if self.checks_artifact is not None:
                    rows.append(
                        (
                            self.checks_artifact.run_id,
                            "static_check_report",
                            self.checks_artifact.artifact_metadata,
                        )
                    )
                return _FakeResult(rows=rows)
            if "JOIN task_runs" in sql:
                return _FakeResult(scalar=self.diff_artifact)
            return _FakeResult(scalar=self.checks_artifact)

        if "FROM tool_executions" in sql:
            if "SELECT count(*)" in sql:
                return _FakeResult(scalar=len(self.executions))
            if "tool_executions.duration_ms" in sql and "SELECT tool_executions.run_id" in sql:
                return _FakeResult(rows=[(row.run_id, row.duration_ms) for row in self.executions])
            return _FakeResult(scalars=self.executions)

        return _FakeResult()


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://user:pass@localhost:5432/app"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


def _make_task(user_id: uuid.UUID, *, stage: str = "coding_complete") -> Task:
    now = datetime.now(UTC)
    return Task(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        issue_number=7,
        status=TaskStatus.CODING,
        current_stage=stage,
        created_by=user_id,
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        created_at=now,
        updated_at=now,
    )


def _diff_artifact(run_id: uuid.UUID) -> Artifact:
    return Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="code_diff",
        storage_key=f"db://task-runs/{run_id}/code_diff.json",
        artifact_metadata={
            "base_sha": "a" * 40,
            "branch_name": "agent/t-1234",
            "files_changed": 1,
            "insertions": 3,
            "deletions": 1,
            "files": [
                {
                    "path": "app/calc.py",
                    "insertions": 3,
                    "deletions": 1,
                    "status": "modified",
                }
            ],
            "diff_text": (
                "diff --git a/app/calc.py b/app/calc.py\n"
                "--- a/app/calc.py\n"
                "+++ b/app/calc.py\n"
                "@@ -1,2 +1,4 @@\n"
                "-return a + b\n"
                "+return a - b\n"
            ),
            "truncated": False,
            "content_hash": "b" * 64,
        },
        created_at=datetime.now(UTC),
    )


def _checks_artifact(run_id: uuid.UUID, *, passed: bool = True) -> Artifact:
    return Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="static_check_report",
        storage_key=f"db://task-runs/{run_id}/static_check_report.json",
        artifact_metadata={
            "passed": passed,
            "checks": [
                {
                    "command": "ruff check app/calc.py",
                    "exit_code": 0 if passed else 1,
                    "stdout": "All checks passed!" if passed else "E501 line too long",
                    "stderr": "",
                    "duration_ms": 24.0,
                    "timed_out": False,
                    "oom_killed": False,
                    "truncated": False,
                }
            ],
            "changed_python_files": ["app/calc.py"],
            "content_hash": "c" * 64,
        },
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_get_task_and_list_tasks_include_coding_summary() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user.id)
    run_id = uuid.uuid4()
    t0 = datetime.now(UTC)
    session = _CodingApiFakeSession(
        task=task,
        run_id=run_id,
        diff_artifact=_diff_artifact(run_id),
        checks_artifact=_checks_artifact(run_id, passed=True),
        lifecycle_timestamps=[(run_id, t0), (run_id, t0 + timedelta(milliseconds=4250))],
    )

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        detail = await client.get(f"/api/v1/tasks/{task.id}")
        listing = await client.get("/api/v1/tasks")

    assert detail.status_code == 200
    assert detail.json()["coding_summary"] == {
        "files_changed": 1,
        "lines_added": 3,
        "lines_removed": 1,
        "static_checks_passed": True,
        "sandbox_duration_ms": 4250,
    }
    assert listing.status_code == 200
    assert listing.json()["items"][0]["coding_summary"] == detail.json()["coding_summary"]


@pytest.mark.asyncio
async def test_get_task_diff_returns_stats_hash_and_static_checks() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user.id)
    run_id = uuid.uuid4()
    session = _CodingApiFakeSession(
        task=task,
        run_id=run_id,
        diff_artifact=_diff_artifact(run_id),
        checks_artifact=_checks_artifact(run_id, passed=False),
    )

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/diff")

    assert res.status_code == 200
    body = res.json()
    assert body["files_changed"] == 1
    assert body["lines_added"] == 3
    assert body["lines_removed"] == 1
    assert body["content_hash"] == "b" * 64
    assert body["static_check_report"]["passed"] is False
    assert body["static_check_report"]["checks"][0]["command"] == "ruff check app/calc.py"


@pytest.mark.asyncio
async def test_get_task_diff_returns_404_when_missing_or_unowned() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    other_task = _make_task(uuid.uuid4())
    session = _CodingApiFakeSession(task=other_task, run_id=uuid.uuid4(), diff_artifact=None)

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        unowned_res = await client.get(f"/api/v1/tasks/{other_task.id}/diff")
        assert unowned_res.status_code == 404

        owned_task = _make_task(user.id)
        session.task = owned_task
        missing_res = await client.get(f"/api/v1/tasks/{owned_task.id}/diff")
        assert missing_res.status_code == 404
        assert missing_res.json()["detail"]["code"] == "diff_not_found"


@pytest.mark.asyncio
async def test_list_task_executions_returns_truncated_outputs() -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task = _make_task(user.id)
    run_id = uuid.uuid4()
    long_stdout = "x" * 3000
    exec_row = ToolExecution(
        id=uuid.uuid4(),
        run_id=run_id,
        tool_name="run_allowed_command",
        input_summary={
            "operation": "exec",
            "command": "ruff check app/calc.py",
            "target_paths": ["app/calc.py"],
            "exit_code": 0,
            "stdout": long_stdout,
            "stderr": "",
            "output_truncated": False,
            "resource_usage": {"memory_usage_bytes": 4096},
        },
        status="succeeded",
        duration_ms=42,
        created_at=datetime.now(UTC),
    )
    session = _CodingApiFakeSession(task=task, run_id=run_id, executions=[exec_row])

    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/executions")

    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["tool_name"] == "run_allowed_command"
    assert item["command"] == "ruff check app/calc.py"
    assert item["output_truncated"] is True
    assert len(item["stdout"]) == 2048
    assert item["duration_ms"] == 42
