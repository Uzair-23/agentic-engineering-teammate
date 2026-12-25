from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn
from shared_schemas.review import (
    DeterministicPreChecks,
    RepairAttemptRecord,
    ReviewReport,
    ReviewRisk,
    TestCoverageAssessment,
    VerificationResult,
)

from app.api.deps import get_current_user
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import Artifact, Task, TaskStatus, User
from tests.test_task_coding import _FakeResult


class _VerificationFakeSession:
    def __init__(
        self,
        *,
        task: Task,
        run_id: uuid.UUID,
        verification_artifact: Artifact | None,
        tokens: int = 1234,
    ) -> None:
        self.task = task
        self.run_id = run_id
        self.verification_artifact = verification_artifact
        self.tokens = tokens

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = stmt.compile()
        sql = str(compiled)
        params = dict(compiled.params)
        if "FROM tasks" in sql:
            if "SELECT count(*)" in sql:
                return _FakeResult(scalar=1)
            if "WHERE tasks.id =" in sql:
                param_vals = list(params.values())
                match = self.task.id in param_vals and self.task.created_by in param_vals
                return _FakeResult(scalar=self.task if match else None)
            return _FakeResult(scalars=[self.task])

        if "FROM task_runs" in sql:
            return _FakeResult(rows=[(self.run_id, self.task.id)])

        if "FROM agent_events" in sql:
            if "llm_call" in str(params.values()):
                return _FakeResult(
                    rows=[(self.run_id, {"total_tokens": self.tokens, "model": "m"})]
                )
            return _FakeResult(rows=[])

        if "FROM artifacts" in sql:
            if "JOIN task_runs" in sql:
                return _FakeResult(scalar=self.verification_artifact)
            if self.verification_artifact is not None:
                return _FakeResult(
                    rows=[
                        (
                            self.run_id,
                            "verification_result",
                            self.verification_artifact.artifact_metadata,
                        )
                    ]
                )
            return _FakeResult(rows=[])

        if "FROM tool_executions" in sql:
            return _FakeResult(rows=[])

        return _FakeResult()


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://u:p@localhost:5432/db"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev@example.com",
    )


def _sample_verification_result() -> VerificationResult:
    return VerificationResult(
        outcome="ready_for_review",
        reasons=[],
        test_runs=[
            {
                "phase": "relevant",
                "command": "python -m pytest -q",
                "exit_code": 0,
                "duration_s": 0.4,
                "counts": {"passed": 3, "failed": 0, "errors": 0, "skipped": 0},
                "failures": [],
                "classification": "passed",
                "flaky": False,
                "output_truncated": False,
                "truncated_failures_count": 0,
            }
        ],
        repair_attempts=[
            RepairAttemptRecord(
                attempt=1,
                failures_before=1,
                failures_after=0,
                tokens_used=500,
                llm_calls=1,
                duration_s=1.2,
                result="applied",
            )
        ],
        review_report=ReviewReport(
            matches_plan=True,
            correctness_risks=[
                ReviewRisk(
                    description="Check boundary",
                    severity="low",
                    file="app/calc.py",
                    line_range="1-2",
                )
            ],
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_calc.py"],
                reasoning="Covered",
            ),
            summary="Looks good",
        ),
        pre_checks=DeterministicPreChecks(files_changed=1, insertions=2, deletions=1),
        base_sha="a" * 40,
        diff_hash="b" * 64,
    )


@pytest.mark.asyncio
async def test_get_task_verification_and_summary() -> None:
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)

    user = User(id=user_id, email="dev@example.com")
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=7,
        issue_title="Fix calc",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        current_stage="ready_for_review",
        created_by=user_id,
        idempotency_key="k1",
        created_at=now,
        updated_at=now,
    )
    ver_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="verification_result",
        storage_key="db://v",
        artifact_metadata=_sample_verification_result().model_dump(mode="json"),
        created_at=now,
    )
    fake_session = _VerificationFakeSession(
        task=task, run_id=run_id, verification_artifact=ver_art, tokens=4321
    )

    app = create_app(_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user

    async def _db_override() -> Any:
        yield fake_session

    app.dependency_overrides[get_db_session] = _db_override

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_resp = await client.get(f"/api/v1/tasks/{task_id}")
        assert task_resp.status_code == 200
        task_data = task_resp.json()
        assert task_data["verification_summary"] == {
            "outcome": "ready_for_review",
            "reasons": [],
            "repair_attempts_used": 1,
            "tests_passed": 3,
            "tests_failed": 0,
            "total_tokens": 4321,
        }

        ver_resp = await client.get(f"/api/v1/tasks/{task_id}/verification")
        assert ver_resp.status_code == 200
        ver_data = ver_resp.json()
        assert ver_data["verification"]["outcome"] == "ready_for_review"
        assert len(ver_data["verification"]["repair_attempts"]) == 1


@pytest.mark.asyncio
async def test_get_task_verification_returns_404_when_missing() -> None:
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    now = datetime.now(UTC)

    user = User(id=user_id, email="dev@example.com")
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=8,
        issue_title="Pending",
        status=TaskStatus.ANALYZING,
        current_stage="investigate",
        created_by=user_id,
        idempotency_key="k2",
        created_at=now,
        updated_at=now,
    )
    fake_session = _VerificationFakeSession(
        task=task, run_id=uuid.uuid4(), verification_artifact=None
    )

    app = create_app(_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user

    async def _db_override() -> Any:
        yield fake_session

    app.dependency_overrides[get_db_session] = _db_override

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        ver_resp = await client.get(f"/api/v1/tasks/{task_id}/verification")
        assert ver_resp.status_code == 404
        assert ver_resp.json()["detail"]["code"] == "verification_not_found"
