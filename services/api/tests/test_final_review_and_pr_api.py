from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    DeterministicPreChecks,
    ReviewReport,
    TestCoverageAssessment,
    VerificationResult,
    compute_canonical_hash,
)

from app.api.deps import get_current_user, get_task_enqueuer
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    PullRequest,
    Task,
    TaskRun,
    TaskStatus,
    User,
)


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://u:p@localhost:5432/db"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


class _FakeEnqueuer:
    def __init__(self, *, fail_enqueue: bool = False) -> None:
        self.fail_enqueue = fail_enqueue
        self.resumes: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def enqueue_investigation(self, _task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        return f"run:{run_id}"

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        if self.fail_enqueue:
            raise ConnectionError("Redis unavailable")
        self.resumes.append((run_id, approval_id))
        return f"resume:{approval_id}"

    def close(self) -> None:
        return None


def _diff_meta(base_sha: str = "a" * 40) -> tuple[CodeDiffArtifactMetadata, str]:
    files = [CodeDiffFileStat(path="app/calc.py", insertions=2, deletions=1, status="modified")]
    payload = {
        "base_sha": base_sha,
        "branch_name": "agent/t1-r1",
        "files_changed": 1,
        "insertions": 2,
        "deletions": 1,
        "files": [f.model_dump(mode="json") for f in files],
        "diff_text": "diff --git a/app/calc.py b/app/calc.py",
        "truncated": False,
    }
    diff_hash = compute_canonical_hash(payload)
    return (
        CodeDiffArtifactMetadata(
            base_sha=base_sha,
            branch_name="agent/t1-r1",
            files_changed=1,
            insertions=2,
            deletions=1,
            files=files,
            diff_text="diff --git a/app/calc.py b/app/calc.py",
            truncated=False,
            content_hash=diff_hash,
        ),
        diff_hash,
    )


def _verification_meta(
    *,
    outcome: str = "ready_for_review",
    diff_hash: str,
    base_sha: str = "a" * 40,
) -> tuple[VerificationResult, str]:
    vr = VerificationResult(
        outcome=outcome,  # type: ignore[arg-type]
        reasons=[] if outcome == "ready_for_review" else ["REPAIR_LIMIT_EXCEEDED"],
        test_runs=[],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_calc.py"],
                reasoning="Covered",
            ),
            summary="Clean",
        ),
        pre_checks=DeterministicPreChecks(files_changed=1, insertions=2, deletions=1),
        base_sha=base_sha,
        diff_hash=diff_hash,
    )
    return vr, compute_canonical_hash(vr)


class _FinalReviewFakeDB:
    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        ver_art: Artifact,
        diff_art: Artifact,
        approval: Approval | None = None,
        pr_row: PullRequest | None = None,
    ) -> None:
        self.task = task
        self.run = run
        self.ver_art = ver_art
        self.diff_art = diff_art
        self.approvals: dict[uuid.UUID, Approval] = {approval.id: approval} if approval else {}
        self.pr_row = pr_row
        self.events: list[AgentEvent] = []
        self.atomic_lock = asyncio.Lock()

    def session_factory(self) -> Any:
        db = self

        class _Session:
            def __init__(self) -> None:
                self._staged: list[AgentEvent] = []

            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = datetime.now(UTC)
                if isinstance(obj, AgentEvent):
                    self._staged.append(obj)

            async def commit(self) -> None:
                db.events.extend(self._staged)
                self._staged.clear()

            async def execute(self, stmt: Any, **_kwargs: Any) -> Any:
                sql = str(stmt)
                params = stmt.compile().params

                class _Res:
                    def __init__(self, scalar: Any = None) -> None:
                        self._scalar = scalar

                    def scalar_one_or_none(self) -> Any:
                        return self._scalar

                if sql.startswith("UPDATE approvals"):
                    async with db.atomic_lock:
                        now = datetime.now(UTC)
                        target_id = params.get("id_1")
                        target = (
                            db.approvals.get(target_id)
                            if isinstance(target_id, uuid.UUID)
                            else None
                        )
                        if target is None:
                            return _Res(None)
                        if (
                            target.decision is None
                            and target.status == "pending"
                            and target.expires_at is not None
                            and target.expires_at > now
                            and target.diff_hash == params.get("diff_hash_1")
                            and target.verification_result_hash
                            == params.get("verification_result_hash_1")
                            and target.base_sha == params.get("base_sha_1")
                        ):
                            target.decision = params.get("decision")
                            target.status = str(params.get("status"))
                            target.comment = params.get("comment")
                            target.decided_by = params.get("decided_by")
                            target.decided_at = now
                            target.updated_at = now
                            return _Res(target)
                        return _Res(None)

                if "FROM tasks" in sql:
                    return _Res(db.task)
                if "FROM task_runs" in sql:
                    return _Res(db.run)
                if "FROM pull_requests" in sql:
                    return _Res(db.pr_row)
                if "FROM artifacts" in sql:
                    if "verification_result" in str(params.values()):
                        return _Res(db.ver_art)
                    return _Res(db.diff_art)
                if "FROM approvals" in sql:
                    appr = next(iter(db.approvals.values()), None)
                    return _Res(appr)
                return _Res(None)

        return _Session()


def _wire_app(db: _FinalReviewFakeDB, user: User, enqueuer: _FakeEnqueuer) -> Any:
    app = create_app(_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_task_enqueuer] = lambda: enqueuer

    async def _db_override() -> Any:
        yield db.session_factory()

    app.dependency_overrides[get_db_session] = _db_override
    return app


@pytest.mark.asyncio
async def test_final_review_approve_replay_and_concurrent_race() -> None:
    user = User(id=uuid.uuid4(), email="dev@example.com")
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)

    diff_meta, diff_hash = _diff_meta()
    ver_meta, ver_hash = _verification_meta(outcome="ready_for_review", diff_hash=diff_hash)
    diff_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="code_diff",
        storage_key="db://diff",
        artifact_metadata=diff_meta.model_dump(mode="json"),
        created_at=now,
    )
    ver_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="verification_result",
        storage_key="db://ver",
        artifact_metadata=ver_meta.model_dump(mode="json"),
        created_at=now,
    )
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=10,
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        current_stage="ready_for_review",
        created_by=user.id,
        idempotency_key="k1",
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.AWAITING_HUMAN_REVIEW)
    approval = Approval(
        id=uuid.uuid4(),
        run_id=run_id,
        approval_type="final_review",
        status="pending",
        diff_artifact_id=diff_art.id,
        verification_artifact_id=ver_art.id,
        diff_hash=diff_hash,
        verification_result_hash=ver_hash,
        base_sha="a" * 40,
        expires_at=now + timedelta(hours=24),
        created_at=now,
        updated_at=now,
    )

    db = _FinalReviewFakeDB(
        task=task, run=run, ver_art=ver_art, diff_art=diff_art, approval=approval
    )
    enqueuer = _FakeEnqueuer()
    app = _wire_app(db, user, enqueuer)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Stale hash fails with 409
        stale_resp = await client.post(
            f"/api/v1/tasks/{task_id}/final-review/decision",
            json={
                "decision": "approve",
                "diff_hash": "0" * 64,
                "verification_result_hash": ver_hash,
                "base_sha": "a" * 40,
            },
        )
        assert stale_resp.status_code == 409
        assert stale_resp.json()["detail"]["code"] == "final_review_changed"

        # Concurrent approve vs reject: one wins, the other gets 409 already_decided
        r1, r2 = await asyncio.gather(
            client.post(
                f"/api/v1/tasks/{task_id}/final-review/decision",
                json={
                    "decision": "approve",
                    "diff_hash": diff_hash,
                    "verification_result_hash": ver_hash,
                    "base_sha": "a" * 40,
                },
            ),
            client.post(
                f"/api/v1/tasks/{task_id}/final-review/decision",
                json={
                    "decision": "reject",
                    "diff_hash": diff_hash,
                    "verification_result_hash": ver_hash,
                    "base_sha": "a" * 40,
                },
            ),
        )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [200, 409]
        assert len(enqueuer.resumes) == 1

        # Identical replay of the winning decision returns 200
        winner = "approve" if r1.status_code == 200 else "reject"
        replay = await client.post(
            f"/api/v1/tasks/{task_id}/final-review/decision",
            json={
                "decision": winner,
                "diff_hash": diff_hash,
                "verification_result_hash": ver_hash,
                "base_sha": "a" * 40,
            },
        )
        assert replay.status_code == 200


@pytest.mark.asyncio
async def test_needs_human_review_blocks_approve_and_allows_dismiss() -> None:
    user = User(id=uuid.uuid4(), email="dev@example.com")
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)

    diff_meta, diff_hash = _diff_meta()
    ver_meta, ver_hash = _verification_meta(outcome="needs_human_review", diff_hash=diff_hash)
    diff_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="code_diff",
        storage_key="db://diff",
        artifact_metadata=diff_meta.model_dump(mode="json"),
        created_at=now,
    )
    ver_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="verification_result",
        storage_key="db://ver",
        artifact_metadata=ver_meta.model_dump(mode="json"),
        created_at=now,
    )
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=11,
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        current_stage="needs_human_review",
        created_by=user.id,
        idempotency_key="k2",
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.AWAITING_HUMAN_REVIEW)
    db = _FinalReviewFakeDB(task=task, run=run, ver_art=ver_art, diff_art=diff_art)
    enqueuer = _FakeEnqueuer()
    app = _wire_app(db, user, enqueuer)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # Approve is forbidden for needs_human_review
        bad = await client.post(
            f"/api/v1/tasks/{task_id}/final-review/decision",
            json={
                "decision": "approve",
                "diff_hash": diff_hash,
                "verification_result_hash": ver_hash,
                "base_sha": "a" * 40,
            },
        )
        assert bad.status_code == 409
        assert bad.json()["detail"]["code"] == "final_review_not_approvable"

        # Dismiss transitions to CANCELLED with FINAL_REVIEW_REJECTED
        dismiss = await client.post(
            f"/api/v1/tasks/{task_id}/final-review/decision",
            json={
                "decision": "dismiss",
                "diff_hash": diff_hash,
                "verification_result_hash": ver_hash,
                "base_sha": "a" * 40,
                "comment": "Closing out",
            },
        )
        assert dismiss.status_code == 200
        assert dismiss.json()["decision"] == "rejected"
        assert task.status == TaskStatus.CANCELLED
        assert task.failure_reason == "FINAL_REVIEW_REJECTED"
        assert enqueuer.resumes == []


@pytest.mark.asyncio
async def test_get_and_retry_pull_request_endpoints() -> None:
    user = User(id=uuid.uuid4(), email="dev@example.com")
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    now = datetime.now(UTC)

    diff_meta, diff_hash = _diff_meta()
    ver_meta, ver_hash = _verification_meta(outcome="ready_for_review", diff_hash=diff_hash)
    diff_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="code_diff",
        storage_key="db://diff",
        artifact_metadata=diff_meta.model_dump(mode="json"),
        created_at=now,
    )
    ver_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="verification_result",
        storage_key="db://ver",
        artifact_metadata=ver_meta.model_dump(mode="json"),
        created_at=now,
    )
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=12,
        status=TaskStatus.CREATING_PR,
        current_stage="pr_retry_available",
        failure_reason="GITHUB_PERMISSION_NOT_GRANTED",
        created_by=user.id,
        idempotency_key="k3",
        created_at=now,
        updated_at=now,
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.CREATING_PR)
    approval = Approval(
        id=uuid.uuid4(),
        run_id=run_id,
        approval_type="final_review",
        status="approved",
        decision="approved",
        diff_hash=diff_hash,
        verification_result_hash=ver_hash,
        base_sha="a" * 40,
        decided_at=now,
        expires_at=now + timedelta(hours=24),
        applied_at=now,
        created_at=now,
        updated_at=now,
    )
    pr_row = PullRequest(
        id=uuid.uuid4(),
        task_id=task_id,
        run_id=run_id,
        repository_id=task.repository_id,
        branch_name="agent/t1-r1",
        base_sha="a" * 40,
        base_branch="main",
        commit_sha="b" * 40,
        tree_sha="c" * 40,
        publish_state="BRANCH_CREATED",
        failure_reason="GITHUB_PERMISSION_NOT_GRANTED",
        attempts=1,
        head_modified_externally=False,
        created_at=now,
        updated_at=now,
    )
    db = _FinalReviewFakeDB(
        task=task,
        run=run,
        ver_art=ver_art,
        diff_art=diff_art,
        approval=approval,
        pr_row=pr_row,
    )
    enqueuer = _FakeEnqueuer()
    app = _wire_app(db, user, enqueuer)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        pr_resp = await client.get(f"/api/v1/tasks/{task_id}/pull-request")
        assert pr_resp.status_code == 200
        assert pr_resp.json()["publish_state"] == "BRANCH_CREATED"

        retry_resp = await client.post(f"/api/v1/tasks/{task_id}/pull-request/retry")
        assert retry_resp.status_code == 200
        assert retry_resp.json()["enqueued"] is True
        assert enqueuer.resumes == [(run_id, approval.id)]
