from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from github_client import GitHubCompareResult, GitHubPullRequest
from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEvidence,
    DeterministicPreChecks,
    ImplementationPlan,
    InvestigationFact,
    InvestigationReport,
    InvestigationRunMetadata,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    RelevantFile,
    ReviewReport,
    TestCounts,
    TestCoverageAssessment,
    TestRunResult,
    VerificationResult,
    compute_canonical_hash,
    compute_plan_hash,
)
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import (
    get_current_user,
    get_github_client,
    get_optional_github_client,
    get_task_enqueuer,
)
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    User,
)


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("TEST_DATABASE_URL or DATABASE_URL must be set")
    return url


@pytest_asyncio.fixture
async def integration_db_session() -> AsyncIterator[AsyncSession]:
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


class _FakeEnqueuer:
    def __init__(self) -> None:
        self.resumes: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def enqueue_investigation(self, _task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        return f"run:{run_id}"

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        self.resumes.append((run_id, approval_id))
        return f"resume:{approval_id}"

    def close(self) -> None:
        return None


class _MockGitHubClient:
    def __init__(self) -> None:
        self.compare_result = GitHubCompareResult(
            status="behind",
            ahead_by=0,
            behind_by=3,
            total_commits=3,
            files=["app/calc.py", "README.md"],
        )
        self.pr_result = GitHubPullRequest(
            id=9001,
            number=42,
            node_id="PR_kwDO42",
            html_url=AnyHttpUrl("https://github.com/octo-org/demo-repo/pull/42"),
            state="closed",
            draft=False,
            merged=True,
            merged_at=datetime(2026, 12, 25, 20, 30, tzinfo=UTC),
            title="Fix #12: Fix calc bug",
            head_ref="agent/issue-12",
            head_sha="f" * 40,
            base_ref="main",
            base_sha="a" * 40,
        )

    async def compare_commits(
        self,
        _installation_id: int,
        _owner: str,
        _repo: str,
        *,
        base: str,
        head: str,
    ) -> GitHubCompareResult:
        _ = (base, head)
        return self.compare_result

    async def get_pull_request(
        self,
        _installation_id: int,
        _owner: str,
        _repo: str,
        _pr_number: int,
    ) -> GitHubPullRequest:
        return self.pr_result

    async def aclose(self) -> None:
        return None


def _build_app(
    session: AsyncSession,
    user: User,
    github_client: _MockGitHubClient,
    *,
    github_write_enabled: bool = True,
) -> tuple[FastAPI, _FakeEnqueuer]:
    settings = Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(_get_test_database_url()),
        REDIS_URL=RedisDsn("redis://127.0.0.1:6379/0"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL=user.email,
        GITHUB_WRITE_ENABLED=github_write_enabled,
    )
    app = create_app(settings=settings)
    enqueuer = _FakeEnqueuer()

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_task_enqueuer] = lambda: enqueuer
    app.dependency_overrides[get_github_client] = lambda: github_client
    app.dependency_overrides[get_optional_github_client] = lambda: github_client
    app.state.github_client = github_client
    return app, enqueuer


async def _seed_full_task(
    session: AsyncSession,
    *,
    status: TaskStatus = TaskStatus.AWAITING_HUMAN_REVIEW,
    current_stage: str = "final_review",
    outcome: str = "ready_for_review",
) -> dict[str, Any]:
    now = datetime.now(UTC)
    user = User(email=f"reviewer-{uuid.uuid4().hex[:8]}@example.com")
    session.add(user)
    await session.flush()

    inst = GitHubInstallation(
        installation_id=881122,
        account_login="octo-org",
        account_type="Organization",
        user_id=user.id,
    )
    session.add(inst)
    await session.flush()

    repo = Repository(
        installation_id=inst.id,
        github_repo_id=445566,
        owner="octo-org",
        name="demo-repo",
        default_branch="main",
        is_active=True,
    )
    session.add(repo)
    await session.flush()

    task = Task(
        repository_id=repo.id,
        created_by=user.id,
        issue_number=12,
        issue_title="Fix calc bug with <script>alert(1)</script>",
        issue_url="https://github.com/octo-org/demo-repo/issues/12",
        status=status,
        current_stage=current_stage,
        idempotency_key=f"idem-{uuid.uuid4().hex}",
    )
    session.add(task)
    await session.flush()

    run = TaskRun(
        task_id=task.id,
        status=TaskStatus.COMPLETED if status == TaskStatus.COMPLETED else status,
        started_at=now - timedelta(seconds=95),
        completed_at=now - timedelta(seconds=5),
    )
    session.add(run)
    await session.flush()

    session.add(
        AgentEvent(
            run_id=run.id,
            agent="worker",
            event_type="llm_call",
            payload={
                "input_tokens": 1200,
                "output_tokens": 450,
                "reasoning_tokens": 150,
                "total_tokens": 1800,
                "model": "openai/gpt-oss-120b",
            },
        )
    )

    inv = InvestigationReport(
        outcome="investigated",
        issue_summary="Off-by-one error in calc.py.",
        relevant_files=[RelevantFile(path="app/calc.py", reason="Buggy function")],
        evidence=[
            CodeEvidence(
                id="ev1",
                path="app/calc.py",
                start_line=1,
                end_line=5,
                snippet="return a + b - 1",
            )
        ],
        facts=[InvestigationFact(statement="add() subtracts 1", evidence_ids=["ev1"])],
        hypotheses=[],
        missing_information=[],
        recommended_next_step="Remove - 1 in add()",
        metadata=InvestigationRunMetadata(
            llm_calls=1,
            tokens=100,
            model="openai/gpt-oss-120b",
            prompt_version="v1",
        ),
    )
    session.add(
        Artifact(
            run_id=run.id,
            artifact_type="investigation_report",
            storage_key="inline://inv",
            artifact_metadata=inv.model_dump(mode="json"),
        )
    )

    plan = ImplementationPlan(
        objective="Fix add() in app/calc.py",
        summary="Return a + b without subtracting 1.",
        files_to_change=[PlanFileChange(path="app/calc.py", change="modify", reason="Fix bug")],
        steps=[
            PlanStep(
                id="s1",
                type="modify",
                description="Update return statement in app/calc.py",
                files=["app/calc.py"],
            )
        ],
        tests=[PlanTest(path="tests/test_calc.py", action="update", description="Verify fix")],
        test_commands=["pytest tests/test_calc.py"],
        risks=[],
        assumptions=[],
    )
    plan_meta = PlanArtifactMetadata(
        version=1,
        content_hash=compute_plan_hash(plan),
        commit_sha="a" * 40,
        plan=plan,
        validation=PlanValidationResult(valid=True, warnings=["Plan warning example"]),
    )
    plan_art = Artifact(
        run_id=run.id,
        artifact_type="implementation_plan",
        storage_key="inline://plan",
        artifact_metadata=plan_meta.model_dump(mode="json"),
    )
    session.add(plan_art)
    await session.flush()

    plan_approval = Approval(
        run_id=run.id,
        approval_type="plan_approval",
        plan_artifact_id=plan_art.id,
        plan_version=1,
        plan_hash=plan_meta.content_hash,
        status="approved",
        decision="approved",
        decided_by=user.id,
        decided_at=now - timedelta(minutes=2),
        expires_at=now + timedelta(minutes=30),
    )
    session.add(plan_approval)

    base_sha = "a" * 40
    files = [CodeDiffFileStat(path="app/calc.py", insertions=1, deletions=1, status="modified")]
    diff_payload = {
        "base_sha": base_sha,
        "branch_name": "agent/issue-12",
        "files_changed": 1,
        "insertions": 1,
        "deletions": 1,
        "files": [f.model_dump(mode="json") for f in files],
        "diff_text": "diff --git a/app/calc.py b/app/calc.py",
        "truncated": False,
    }
    diff_hash = compute_canonical_hash(diff_payload)
    diff_meta = CodeDiffArtifactMetadata(
        base_sha=base_sha,
        branch_name="agent/issue-12",
        files_changed=1,
        insertions=1,
        deletions=1,
        files=files,
        diff_text="diff --git a/app/calc.py b/app/calc.py",
        truncated=False,
        content_hash=diff_hash,
    )
    session.add(
        Artifact(
            run_id=run.id,
            artifact_type="code_diff",
            storage_key="inline://diff",
            artifact_metadata=diff_meta.model_dump(mode="json"),
        )
    )

    test_res = TestRunResult(
        phase="relevant",
        command="pytest tests/test_calc.py",
        exit_code=0,
        duration_s=1.2,
        counts=TestCounts(passed=3, failed=0, errors=0, skipped=0),
        classification="passed",
    )
    session.add(
        Artifact(
            run_id=run.id,
            artifact_type="test_run",
            storage_key="inline://test",
            artifact_metadata=test_res.model_dump(mode="json"),
        )
    )

    ver_res = VerificationResult(
        outcome=outcome,  # type: ignore[arg-type]
        reasons=[] if outcome == "ready_for_review" else ["REPAIR_LIMIT_EXCEEDED"],
        test_runs=[test_res.model_dump(mode="json")],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_calc.py"],
                reasoning="Covered by targeted test",
            ),
            summary="Clean change.",
            review_incomplete=False,
        ),
        pre_checks=DeterministicPreChecks(files_changed=1, insertions=1, deletions=1),
        base_sha=base_sha,
        diff_hash=diff_hash,
    )
    ver_hash = compute_canonical_hash(ver_res)
    session.add(
        Artifact(
            run_id=run.id,
            artifact_type="verification_result",
            storage_key="inline://ver",
            artifact_metadata=ver_res.model_dump(mode="json"),
        )
    )

    final_approval = Approval(
        run_id=run.id,
        approval_type="final_review",
        diff_hash=diff_hash,
        verification_result_hash=ver_hash,
        base_sha=base_sha,
        status="pending",
        expires_at=now + timedelta(minutes=60),
    )
    session.add(final_approval)
    await session.flush()

    return {
        "user": user,
        "repo": repo,
        "task": task,
        "run": run,
        "diff_hash": diff_hash,
        "ver_hash": ver_hash,
        "base_sha": base_sha,
        "final_approval": final_approval,
    }


@pytest.mark.asyncio
async def test_get_final_review_and_decide_with_verification_hash(
    integration_db_session: AsyncSession,
) -> None:
    seeded = await _seed_full_task(integration_db_session)
    mock_gh = _MockGitHubClient()
    app, enqueuer = _build_app(
        integration_db_session,
        seeded["user"],
        mock_gh,
        github_write_enabled=True,
    )
    transport = httpx.ASGITransport(app=app)
    task_id = seeded["task"].id

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.get(f"/api/v1/tasks/{task_id}/final-review")
            assert res.status_code == 200
            data = res.json()
            assert data["verdict"] == "ready_for_review"
            assert data["github_write_enabled"] is True
            assert data["diff_hash"] == seeded["diff_hash"]
            assert data["verification_hash"] == seeded["ver_hash"]
            assert data["pr_preview"]["title"].startswith("Fix #12:")
            assert "<script>" not in data["pr_preview"]["title"]
            assert "Closes #12" in data["pr_preview"]["body"]
            assert any("behind" in w or "advanced by 3" in w for w in data["publish_warnings"])
            assert any("app/calc.py" in w for w in data["publish_warnings"])

            # Submit decision using verification_hash alias and omitting base_sha
            dec_res = await client.post(
                f"/api/v1/tasks/{task_id}/final-review/decision",
                json={
                    "decision": "approve",
                    "diff_hash": seeded["diff_hash"],
                    "verification_hash": seeded["ver_hash"],
                    "comment": "Looks great",
                },
            )
            assert dec_res.status_code == 200
            assert dec_res.json()["decision"] == "approved"
            assert len(enqueuer.resumes) == 1
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_pull_request_refresh_retry_on_completed_and_report(
    integration_db_session: AsyncSession,
) -> None:
    seeded = await _seed_full_task(
        integration_db_session,
        status=TaskStatus.COMPLETED,
        current_stage="pr_created",
    )
    pr = PullRequest(
        task_id=seeded["task"].id,
        run_id=seeded["run"].id,
        repository_id=seeded["repo"].id,
        branch_name="agent/issue-12",
        base_sha=seeded["base_sha"],
        base_branch="main",
        commit_sha="b" * 40,
        tree_sha="c" * 40,
        pr_number=42,
        pr_node_id="PR_kwDO42",
        pr_url="https://github.com/octo-org/demo-repo/pull/42",
        pr_state="draft",
        publish_state="PR_CREATED",
    )
    integration_db_session.add(pr)
    await integration_db_session.flush()

    mock_gh = _MockGitHubClient()
    app, enqueuer = _build_app(integration_db_session, seeded["user"], mock_gh)
    transport = httpx.ASGITransport(app=app)
    task_id = seeded["task"].id

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Retry on COMPLETED returns existing PR without re-enqueueing
            retry_res = await client.post(f"/api/v1/tasks/{task_id}/pull-request/retry")
            assert retry_res.status_code == 200
            retry_body = retry_res.json()
            assert retry_body["enqueued"] is False
            assert retry_body["pull_request"]["pr_number"] == 42
            assert enqueuer.resumes == []

            # 2. Refresh reads from GitHub and updates merged state + head_modified_externally
            refresh_res = await client.post(f"/api/v1/tasks/{task_id}/pull-request/refresh")
            assert refresh_res.status_code == 200
            refresh_body = refresh_res.json()
            assert refresh_body["pr_state"] == "merged"
            assert refresh_body["merged_at"] is not None
            assert refresh_body["head_modified_externally"] is True
            assert refresh_body["base_behind_by"] == 3

            # 3. Consolidated final report
            report_res = await client.get(f"/api/v1/tasks/{task_id}/report")
            assert report_res.status_code == 200
            report = report_res.json()
            assert report["task"]["issue_number"] == 12
            assert report["repository"]["owner"] == "octo-org"
            assert report["investigation"]["outcome"] == "investigated"
            assert report["plan"]["approved_by_login"] == seeded["user"].email
            assert report["plan"]["approved_at"] is not None
            assert report["changes"]["files_changed"] == 1
            assert len(report["test_runs"]) == 1
            assert report["verification"]["outcome"] == "ready_for_review"
            assert report["pull_request"]["pr_state"] == "merged"
            assert report["totals"]["total_tokens"] == 1800
            assert report["totals"]["duration_seconds"] == pytest.approx(90.0, abs=1.0)
            assert any("Plan warning example" in w for w in report["warnings"])
            assert any("modified externally" in w for w in report["warnings"])
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
