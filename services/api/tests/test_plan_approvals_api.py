from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn
from shared_schemas import (
    ImplementationPlan,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    compute_plan_hash,
)

from app.api.deps import get_current_user, get_task_enqueuer
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import AgentEvent, Approval, Artifact, Task, TaskRun, TaskStatus, User


def _make_settings() -> Settings:
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn("postgresql+asyncpg://u:p@localhost:5432/db"),
        REDIS_URL=RedisDsn("redis://localhost:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
    )


def _sample_plan(objective: str = "Fix bug") -> ImplementationPlan:
    return ImplementationPlan(
        objective=objective,
        summary="Fix bug cleanly.",
        steps=[
            PlanStep(id="s1", type="inspect", description="Inspect file", files=["app/main.py"]),
            PlanStep(id="s2", type="modify", description="Modify file", files=["app/main.py"]),
            PlanStep(id="s3", type="test", description="Run tests", files=["tests/test_main.py"]),
        ],
        files_to_change=[
            PlanFileChange(path="app/main.py", change="modify", reason="Fix edge case")
        ],
        tests=[
            PlanTest(path="tests/test_main.py", action="update", description="Add regression test")
        ],
        test_commands=["pytest tests/test_main.py"],
        risks=[PlanRisk(description="Minimal risk", mitigation="Unit test")],
        assumptions=["Python 3.12"],
    )


class _FakePlanEnqueuer:
    def __init__(self, *, fail_enqueue: bool = False) -> None:
        self.fail_enqueue = fail_enqueue
        self.resumes: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def enqueue_investigation(self, _task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        return f"run:{run_id}"

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        if self.fail_enqueue:
            raise ConnectionError("Simulated Redis failure after DB commit")
        self.resumes.append((run_id, approval_id))
        return f"resume:{approval_id}"

    def close(self) -> None:
        return None


class _AtomicApprovalDB:
    """Simulates PostgreSQL atomic conditional UPDATE ... WHERE ... RETURNING."""

    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        artifacts: list[Artifact],
        approvals: list[Approval],
    ) -> None:
        self.task = task
        self.run = run
        self.artifacts = list(artifacts)
        self.approvals = {a.id: a for a in approvals}
        self.events: list[AgentEvent] = []
        self.commits = 0
        self.atomic_lock = asyncio.Lock()
        self.seen_update_sql: list[str] = []

    def session_factory(self) -> Any:
        db = self

        class _Session:
            def __init__(self) -> None:
                self._staged_events: list[AgentEvent] = []

            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = datetime.now(UTC)
                if isinstance(obj, AgentEvent):
                    self._staged_events.append(obj)

            async def commit(self) -> None:
                db.commits += 1
                db.events.extend(self._staged_events)
                self._staged_events.clear()

            async def rollback(self) -> None:
                self._staged_events.clear()

            async def execute(self, stmt: Any, **_kwargs: Any) -> Any:
                sql = str(stmt)
                params = stmt.compile().params

                class _Scalars:
                    def __init__(self, items: list[Any]) -> None:
                        self._items = items

                    def all(self) -> list[Any]:
                        return list(self._items)

                class _Res:
                    def __init__(self, scalar: Any = None, items: list[Any] | None = None) -> None:
                        self._scalar = scalar
                        self._items = items or []

                    def scalar_one_or_none(self) -> Any:
                        return self._scalar

                    def scalar_one(self) -> Any:
                        return self._scalar

                    def scalars(self) -> _Scalars:
                        return _Scalars(self._items)

                if sql.startswith("UPDATE approvals"):
                    db.seen_update_sql.append(sql)
                    async with db.atomic_lock:
                        now = datetime.now(UTC)
                        target_id = params.get("id_1")
                        target = (
                            db.approvals.get(target_id)
                            if isinstance(target_id, uuid.UUID)
                            else None
                        )
                        if target is None:
                            return _Res(scalar=None)
                        if (
                            target.decision is not None
                            or target.status != "pending"
                            or target.expires_at is None
                            or target.expires_at <= now
                            or target.plan_version != params.get("plan_version_1")
                            or target.plan_hash != params.get("plan_hash_1")
                        ):
                            return _Res(scalar=None)

                        target.decision = params["decision"]
                        target.status = params["status"]
                        target.comment = params["comment"]
                        target.decided_by = params["decided_by"]
                        target.decided_at = now
                        target.updated_at = now
                        return _Res(scalar=target)

                if "SELECT count(*)" in sql and "FROM approvals" in sql:
                    count = sum(
                        1
                        for a in db.approvals.values()
                        if a.approval_type == "plan_approval" and a.decision == "revision_requested"
                    )
                    return _Res(scalar=count)

                if "FROM tasks" in sql:
                    req_user_id = params.get("created_by_1")
                    req_task_id = params.get("id_1")
                    if req_task_id == db.task.id and req_user_id == db.task.created_by:
                        return _Res(scalar=db.task)
                    return _Res(scalar=None)

                if "FROM artifacts" in sql:
                    ordered = sorted(db.artifacts, key=lambda a: (a.created_at, str(a.id)))
                    if "DESC" in sql:
                        return _Res(scalar=ordered[-1] if ordered else None)
                    return _Res(items=ordered)

                if "FROM approvals" in sql:
                    for val in params.values():
                        if isinstance(val, uuid.UUID) and val in db.approvals:
                            return _Res(scalar=db.approvals[val])
                        if isinstance(val, uuid.UUID):
                            matched = [
                                a for a in db.approvals.values() if a.plan_artifact_id == val
                            ]
                            if matched:
                                return _Res(scalar=matched[-1])
                    ordered_appr = sorted(
                        db.approvals.values(), key=lambda a: (a.created_at, str(a.id))
                    )
                    return _Res(items=ordered_appr)

                return _Res()

        async def _dep() -> AsyncIterator[_Session]:
            yield _Session()

        return _dep


def _seed_api_state(
    *,
    version: int = 1,
    expires_delta: timedelta = timedelta(hours=24),
    prior_revisions: int = 0,
    warnings: list[str] | None = None,
) -> tuple[User, Task, TaskRun, list[Artifact], list[Approval], str]:
    now = datetime.now(UTC)
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    task = Task(
        id=task_id,
        repository_id=uuid.uuid4(),
        issue_number=7,
        status=TaskStatus.AWAITING_PLAN_APPROVAL,
        current_stage="await_plan_approval",
        created_by=user.id,
        idempotency_key=f"idem-{task_id}",
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.AWAITING_PLAN_APPROVAL)

    artifacts: list[Artifact] = []
    approvals: list[Approval] = []
    for rev in range(1, prior_revisions + 1):
        p = _sample_plan(f"Objective v{rev}")
        h = compute_plan_hash(p)
        art = Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="implementation_plan",
            storage_key=f"db://plan/v{rev}.json",
            artifact_metadata=PlanArtifactMetadata(
                version=rev,
                plan=p,
                content_hash=h,
                validation=PlanValidationResult(valid=True, warnings=[]),
                commit_sha="a" * 40,
                revision_round=rev - 1,
            ).model_dump(mode="json"),
            created_at=now - timedelta(minutes=10 - rev),
        )
        appr = Approval(
            id=uuid.uuid4(),
            run_id=run_id,
            approval_type="plan_approval",
            status="revision_requested",
            plan_artifact_id=art.id,
            plan_version=rev,
            plan_hash=h,
            decision="revision_requested",
            comment=f"Revise round {rev}",
            decided_by=user.id,
            decided_at=now - timedelta(minutes=9 - rev),
            expires_at=now + timedelta(hours=20),
            applied_at=now - timedelta(minutes=8 - rev),
            created_at=now - timedelta(minutes=10 - rev),
        )
        artifacts.append(art)
        approvals.append(appr)

    latest_plan = _sample_plan(f"Objective v{version}")
    latest_hash = compute_plan_hash(latest_plan)
    latest_art = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="implementation_plan",
        storage_key=f"db://plan/v{version}.json",
        artifact_metadata=PlanArtifactMetadata(
            version=version,
            plan=latest_plan,
            content_hash=latest_hash,
            validation=PlanValidationResult(valid=True, warnings=warnings or []),
            commit_sha="a" * 40,
            revision_round=prior_revisions,
        ).model_dump(mode="json"),
        created_at=now,
    )
    latest_appr = Approval(
        id=uuid.uuid4(),
        run_id=run_id,
        approval_type="plan_approval",
        status="pending",
        plan_artifact_id=latest_art.id,
        plan_version=version,
        plan_hash=latest_hash,
        decision=None,
        expires_at=now + expires_delta,
        created_at=now,
    )
    artifacts.append(latest_art)
    approvals.append(latest_appr)
    return user, task, run, artifacts, approvals, latest_hash


def _build_client_app(
    user: User,
    db: _AtomicApprovalDB,
    enqueuer: _FakePlanEnqueuer,
) -> httpx.AsyncClient:
    app = create_app(settings=_make_settings())
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = db.session_factory()
    app.dependency_overrides[get_task_enqueuer] = lambda: enqueuer
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


@pytest.mark.asyncio
async def test_get_plan_returns_latest_warnings_and_history_and_enforces_ownership() -> None:
    user, task, run, artifacts, approvals, plan_hash = _seed_api_state(
        version=2,
        prior_revisions=1,
        warnings=["Plan touches CI workflow configuration: .github/workflows/ci.yml"],
    )
    db = _AtomicApprovalDB(task=task, run=run, artifacts=artifacts, approvals=approvals)
    enqueuer = _FakePlanEnqueuer()

    async with _build_client_app(user, db, enqueuer) as client:
        res = await client.get(f"/api/v1/tasks/{task.id}/plan")
        assert res.status_code == 200
        body = res.json()
        assert body["latest"]["version"] == 2
        assert body["latest"]["content_hash"] == plan_hash
        assert body["latest"]["warnings"] == [
            "Plan touches CI workflow configuration: .github/workflows/ci.yml"
        ]
        assert body["latest"]["expires_at"] is not None
        assert len(body["history"]) == 2
        assert body["history"][0]["approval"]["decision"] == "revision_requested"

    other_user = User(id=uuid.uuid4(), email="other@example.com")
    async with _build_client_app(other_user, db, enqueuer) as client:
        denied = await client.get(f"/api/v1/tasks/{task.id}/plan")
        assert denied.status_code == 404


@pytest.mark.asyncio
async def test_decide_plan_approve_replay_conflict_and_concurrent_race() -> None:
    user, task, run, artifacts, approvals, plan_hash = _seed_api_state()
    db = _AtomicApprovalDB(task=task, run=run, artifacts=artifacts, approvals=approvals)
    enqueuer = _FakePlanEnqueuer()

    async with _build_client_app(user, db, enqueuer) as client:
        # Concurrent race: approve vs reject at the exact same moment
        r_approve, r_reject = await asyncio.gather(
            client.post(
                f"/api/v1/tasks/{task.id}/plan/decision",
                json={"decision": "approve", "plan_version": 1, "plan_hash": plan_hash},
            ),
            client.post(
                f"/api/v1/tasks/{task.id}/plan/decision",
                json={"decision": "reject", "plan_version": 1, "plan_hash": plan_hash},
            ),
        )
        statuses = sorted([r_approve.status_code, r_reject.status_code])
        assert statuses == [200, 409]
        winner = r_approve if r_approve.status_code == 200 else r_reject
        loser = r_reject if r_approve.status_code == 200 else r_approve
        assert loser.json()["detail"]["code"] == "already_decided"
        assert loser.json()["detail"]["existing_decision"] == winner.json()["decision"]
        assert len(enqueuer.resumes) == 1
        assert db.commits == 1
        assert any(
            "decision IS NULL" in sql and "expires_at >" in sql for sql in db.seen_update_sql
        )

        # Identical replay returns 200 with stored result
        replay = await client.post(
            f"/api/v1/tasks/{task.id}/plan/decision",
            json={
                "decision": "approve" if winner.json()["decision"] == "approved" else "reject",
                "plan_version": 1,
                "plan_hash": plan_hash,
            },
        )
        assert replay.status_code == 200
        assert replay.json()["decision"] == winner.json()["decision"]


@pytest.mark.asyncio
async def test_decide_plan_rejects_stale_hash_expired_and_revision_limits() -> None:
    # 1. Stale version/hash -> 409 plan_changed
    user, task, run, artifacts, approvals, plan_hash = _seed_api_state()
    db = _AtomicApprovalDB(task=task, run=run, artifacts=artifacts, approvals=approvals)
    async with _build_client_app(user, db, _FakePlanEnqueuer()) as client:
        stale_hash = await client.post(
            f"/api/v1/tasks/{task.id}/plan/decision",
            json={"decision": "approve", "plan_version": 1, "plan_hash": "0" * 64},
        )
        assert stale_hash.status_code == 409
        assert stale_hash.json()["detail"]["code"] == "plan_changed"

        stale_ver = await client.post(
            f"/api/v1/tasks/{task.id}/plan/decision",
            json={"decision": "approve", "plan_version": 99, "plan_hash": plan_hash},
        )
        assert stale_ver.status_code == 409
        assert stale_ver.json()["detail"]["code"] == "plan_changed"

    # 2. Expired approval -> 409 approval_expired
    user2, task2, run2, arts2, apprs2, hash2 = _seed_api_state(expires_delta=timedelta(minutes=-1))
    db2 = _AtomicApprovalDB(task=task2, run=run2, artifacts=arts2, approvals=apprs2)
    async with _build_client_app(user2, db2, _FakePlanEnqueuer()) as client:
        exp_res = await client.post(
            f"/api/v1/tasks/{task2.id}/plan/decision",
            json={"decision": "approve", "plan_version": 1, "plan_hash": hash2},
        )
        assert exp_res.status_code == 409
        assert exp_res.json()["detail"]["code"] == "approval_expired"

    # 3. Revise comment validation + 2-revision limit
    user3, task3, run3, arts3, apprs3, hash3 = _seed_api_state(version=3, prior_revisions=2)
    db3 = _AtomicApprovalDB(task=task3, run=run3, artifacts=arts3, approvals=apprs3)
    async with _build_client_app(user3, db3, _FakePlanEnqueuer()) as client:
        empty_comment = await client.post(
            f"/api/v1/tasks/{task3.id}/plan/decision",
            json={"decision": "revise", "plan_version": 3, "plan_hash": hash3, "comment": "   "},
        )
        assert empty_comment.status_code == 422

        too_long = await client.post(
            f"/api/v1/tasks/{task3.id}/plan/decision",
            json={
                "decision": "revise",
                "plan_version": 3,
                "plan_hash": hash3,
                "comment": "x" * 2001,
            },
        )
        assert too_long.status_code == 422

        over_limit = await client.post(
            f"/api/v1/tasks/{task3.id}/plan/decision",
            json={
                "decision": "revise",
                "plan_version": 3,
                "plan_hash": hash3,
                "comment": "Please do a 3rd revision",
            },
        )
        assert over_limit.status_code == 409
        assert over_limit.json()["detail"]["code"] == "revision_limit"


@pytest.mark.asyncio
async def test_crash_between_db_commit_and_enqueue_persists_decision_for_sweeper() -> None:
    user, task, run, artifacts, approvals, plan_hash = _seed_api_state()
    db = _AtomicApprovalDB(task=task, run=run, artifacts=artifacts, approvals=approvals)
    failing_enqueuer = _FakePlanEnqueuer(fail_enqueue=True)

    async with _build_client_app(user, db, failing_enqueuer) as client:
        res = await client.post(
            f"/api/v1/tasks/{task.id}/plan/decision",
            json={"decision": "approve", "plan_version": 1, "plan_hash": plan_hash},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["decision"] == "approved"
        assert body["applied_at"] is None
        assert db.commits == 1
        stored = db.approvals[uuid.UUID(body["approval_id"])]
        assert stored.decision == "approved"
        assert stored.applied_at is None
