from __future__ import annotations

import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
)
from checkout.service import CheckoutReport, cleanup
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, SecretStr
from shared_schemas import (
    CodeEvidence,
    ImplementationPlan,
    InvestigationFact,
    InvestigationHypothesis,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    RelevantFile,
    compute_plan_hash,
)
from sqlalchemy.dialects import postgresql

from core.config import WorkerSettings
from graphs.investigation import build_investigation_graph
from llm.base import LLMRequest, LLMResponse, LLMUsage
from llm.rate_limit import InMemoryDailyQuotaStore
from llm.router import LLMRouter
from policies.plan_guard import PlanApprovalGuardError, require_approved_plan
from prompts.investigation import IssueUnderstandingOutput, LLMInvestigationDraft
from worker.audit import AuditRecorder
from worker.runner import (
    WorkerExecutionContext,
    run_investigation_async,
    run_resume_async,
    sweep_approvals_async,
)


class _InMemoryRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        _ = ex
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def eval(self, *_args: Any) -> int:
        return 1

    async def aclose(self) -> None:
        return None


class _ApprovalFlowDB:
    """In-memory ORM store supporting Tasks, TaskRuns, Artifacts, Approvals, and Events."""

    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        repository: Repository,
        installation: GitHubInstallation,
        snapshot_artifact: Artifact,
    ) -> None:
        self.task = task
        self.run = run
        self.repository = repository
        self.installation = installation
        self.artifacts: dict[uuid.UUID, Artifact] = {snapshot_artifact.id: snapshot_artifact}
        self.approvals: dict[uuid.UUID, Approval] = {}
        self.events: list[AgentEvent] = []
        self.tool_executions: list[ToolExecution] = []
        self.seen_sqls: list[str] = []

    def session_factory(self) -> Any:
        db = self

        class _Session:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                now = datetime.now(UTC)
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = now
                if hasattr(obj, "updated_at") and getattr(obj, "updated_at", None) is None:
                    obj.updated_at = now
                if isinstance(obj, AgentEvent):
                    db.events.append(obj)
                elif isinstance(obj, ToolExecution):
                    db.tool_executions.append(obj)
                elif isinstance(obj, Artifact):
                    db.artifacts[obj.id] = obj
                elif isinstance(obj, Approval):
                    db.approvals[obj.id] = obj

            async def commit(self) -> None:
                return None

            async def execute(self, stmt: Any) -> Any:
                compiled = stmt.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
                sql = str(compiled)
                db.seen_sqls.append(sql)
                params = compiled.params

                class _Scalars:
                    def __init__(self, items: list[Any]) -> None:
                        self._items = items

                    def all(self) -> list[Any]:
                        return list(self._items)

                class _Res:
                    def __init__(
                        self,
                        scalar: Any = None,
                        row: Any = None,
                        items: list[Any] | None = None,
                    ) -> None:
                        self._scalar = scalar
                        self._row = row
                        self._items = items if items is not None else []

                    def scalar_one_or_none(self) -> Any:
                        return self._scalar

                    def scalar_one(self) -> Any:
                        return self._scalar

                    def first(self) -> Any:
                        return self._row

                    def scalars(self) -> _Scalars:
                        return _Scalars(self._items)

                if "SELECT tasks.status" in sql:
                    return _Res(scalar=db.task.status)

                if "FROM artifacts" in sql:
                    if "implementation_plan" in params.values():
                        plans = [
                            a
                            for a in db.artifacts.values()
                            if a.artifact_type == "implementation_plan"
                        ]
                        plans.sort(key=lambda a: (a.created_at, str(a.id)))
                        return _Res(scalar=plans[-1] if plans else None)
                    for val in params.values():
                        if isinstance(val, uuid.UUID) and val in db.artifacts:
                            return _Res(scalar=db.artifacts[val])
                    snapshots = [
                        a
                        for a in db.artifacts.values()
                        if a.run_id == db.run.id and a.artifact_type == "issue_snapshot"
                    ]
                    return _Res(scalar=snapshots[-1] if snapshots else None)

                if "FROM approvals" in sql:
                    if "FOR UPDATE" in sql and "SKIP LOCKED" in sql:
                        now = datetime.now(UTC)
                        if "approvals.decision IS NULL" in sql:
                            expired = [
                                a
                                for a in db.approvals.values()
                                if a.decision is None
                                and a.status == "pending"
                                and a.expires_at is not None
                                and a.expires_at <= now
                            ]
                            return _Res(items=expired)
                        if "approvals.decision IS NOT NULL" in sql:
                            cutoff = now - timedelta(seconds=30)
                            unapplied = [
                                a
                                for a in db.approvals.values()
                                if a.decision is not None
                                and a.applied_at is None
                                and a.decided_at is not None
                                and a.decided_at <= cutoff
                            ]
                            return _Res(items=unapplied)

                    for val in params.values():
                        if isinstance(val, uuid.UUID):
                            if val in db.approvals:
                                return _Res(scalar=db.approvals[val])
                            by_artifact = [
                                a for a in db.approvals.values() if a.plan_artifact_id == val
                            ]
                            if by_artifact:
                                return _Res(scalar=by_artifact[-1])
                    return _Res(scalar=None)

                if "FROM repositories" in sql:
                    return _Res(row=(db.repository, db.installation))
                if "FROM task_runs" in sql:
                    return _Res(scalar=db.run)
                if "FROM tasks" in sql:
                    return _Res(scalar=db.task)
                return _Res()

        @asynccontextmanager
        async def _factory() -> AsyncIterator[_Session]:
            yield _Session()

        return _factory


class _ScriptedLLMProvider:
    def __init__(self, responses: list[BaseModel]) -> None:
        self._responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError(f"Unexpected LLM call for node={request.node}")
        parsed = self._responses.pop(0)
        return LLMResponse(
            text=parsed.model_dump_json(),
            parsed=parsed,
            usage=LLMUsage(
                input_tokens=200, output_tokens=100, reasoning_tokens=10, total_tokens=300
            ),
            latency_ms=5.0,
            provider="groq",
            model="openai/gpt-oss-120b",
            finish_reason="stop",
        )


class _DummyGH:
    async def get_installation_token(self, installation_id: int) -> Any:
        _ = installation_id
        raise AssertionError("Not used")

    async def get_repository(self, installation_id: int, owner: str, name: str) -> Any:
        _ = (installation_id, owner, name)
        raise AssertionError("Not used")


def _make_settings(workspace_root: Path, *, approval_timeout_minutes: int = 1440) -> WorkerSettings:
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("fake-groq-key"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=30,
        LLM_PRIMARY_RPD=1000,
        LLM_PRIMARY_TPM=8000,
        LLM_PRIMARY_TPD=200000,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=2000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-20b",
        LLM_FALLBACK_ENABLED=False,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=2000,
        LLM_MAX_REQUEST_TOKENS=6000,
        TASK_TOKEN_BUDGET=45000,
        APPROVAL_TIMEOUT_MINUTES=approval_timeout_minutes,
        LLM_REQUEST_TIMEOUT_SECONDS=60.0,
        CHECKOUT_WORKSPACE_ROOT=workspace_root,
    )


def _populate_repo(repo_dir: Path) -> None:
    (repo_dir / "src" / "textkit").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        "[project]\nname = 'textkit'\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "textkit" / "slicing.py").write_text(
        "def truncate(text: str, limit: int) -> str:\n"
        "    if limit == 0:\n"
        "        return ''\n"
        "    return text[0] + text[1:limit]\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_slicing.py").write_text(
        "def test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )


def _make_fake_checkout(tmp_path: Path) -> Any:
    async def _fake_checkout(
        _gh: Any,
        *,
        installation_id: int,
        owner: str,
        name: str,
        workspace_root: Path,
        repo_max_size_mb: int,
        repo_max_file_count: int,
        timeout_seconds: float,
        unique_id: str,
    ) -> CheckoutReport:
        _ = (installation_id, owner, name, repo_max_size_mb, repo_max_file_count, timeout_seconds)
        repo_dir = workspace_root / unique_id / "repo"
        _populate_repo(repo_dir)
        return CheckoutReport(
            commit_sha="c" * 40,
            default_branch="main",
            file_count=3,
            size_bytes=256,
            detected_markers=["pyproject.toml"],
            detected_language="python",
            workspace_path=str(repo_dir),
        )

    return _fake_checkout


def _seed_db() -> tuple[Task, TaskRun, _ApprovalFlowDB]:
    user_id = uuid.uuid4()
    inst_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()

    installation = GitHubInstallation(
        id=inst_id,
        user_id=user_id,
        installation_id=42,
        permissions={"contents": "read", "issues": "read"},
    )
    repository = Repository(
        id=repo_id,
        installation_id=inst_id,
        github_repo_id=99,
        owner="acme",
        name="textkit",
        default_branch="main",
    )
    task = Task(
        id=task_id,
        repository_id=repo_id,
        issue_number=1,
        status=TaskStatus.QUEUED,
        current_stage="queued",
        created_by=user_id,
        idempotency_key=f"idem-{task_id}",
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.QUEUED)
    snapshot = Artifact(
        id=uuid.uuid4(),
        run_id=run_id,
        artifact_type="issue_snapshot",
        storage_key=f"db://task-runs/{run_id}/issue_snapshot.json",
        artifact_metadata={
            "untrusted": True,
            "issue_number": 1,
            "title": "truncate fails on empty input",
            "body": "Calling truncate('', 5) raises IndexError",
            "labels": ["bug"],
            "comments": [],
        },
    )
    return (
        task,
        run,
        _ApprovalFlowDB(
            task=task,
            run=run,
            repository=repository,
            installation=installation,
            snapshot_artifact=snapshot,
        ),
    )


def _understanding() -> IssueUnderstandingOutput:
    return IssueUnderstandingOutput(
        issue_summary="truncate('') raises IndexError",
        identifiers=["truncate"],
        filenames=["slicing.py"],
    )


def _draft() -> LLMInvestigationDraft:
    return LLMInvestigationDraft(
        outcome="investigated",
        issue_summary="truncate('') raises IndexError",
        relevant_files=[RelevantFile(path="src/textkit/slicing.py", reason="Target")],
        evidence=[
            CodeEvidence(
                id="ev-1",
                path="src/textkit/slicing.py",
                start_line=1,
                end_line=4,
                snippet=(
                    "def truncate(text: str, limit: int) -> str:\n"
                    "    if limit == 0:\n"
                    "        return ''\n"
                    "    return text[0] + text[1:limit]\n"
                ),
            )
        ],
        facts=[InvestigationFact(statement="Indexes text[0]", evidence_ids=["ev-1"])],
        hypotheses=[
            InvestigationHypothesis(
                description="No empty guard", evidence_ids=["ev-1"], confidence=0.9
            )
        ],
        recommended_next_step="Guard empty text",
    )


def _plan(objective: str = "Fix truncate empty input") -> ImplementationPlan:
    return ImplementationPlan(
        objective=objective,
        summary="Guard empty string before indexing.",
        steps=[
            PlanStep(
                id="s1",
                type="inspect",
                description="Inspect slicing.py",
                files=["src/textkit/slicing.py"],
            ),
            PlanStep(
                id="s2",
                type="modify",
                description="Add empty guard",
                files=["src/textkit/slicing.py"],
            ),
            PlanStep(id="s3", type="test", description="Add test", files=["tests/test_slicing.py"]),
        ],
        files_to_change=[
            PlanFileChange(
                path="src/textkit/slicing.py", change="modify", reason="Guard empty text"
            )
        ],
        tests=[
            PlanTest(path="tests/test_slicing.py", action="update", description="Cover empty input")
        ],
        test_commands=["pytest tests/test_slicing.py"],
        risks=[PlanRisk(description="Behavior shift", mitigation="Add unit test")],
        assumptions=["Return '' for empty string"],
    )


@pytest.mark.asyncio
async def test_pause_approve_and_resume_from_checkpoint(tmp_path: Path) -> None:
    task, run, db = _seed_db()
    settings = _make_settings(tmp_path)
    redis = _InMemoryRedis()
    saver = MemorySaver()
    provider = _ScriptedLLMProvider([_understanding(), _draft(), _plan()])
    router = LLMRouter(
        settings, primary_provider=provider, daily_quota_store=InMemoryDailyQuotaStore()
    )

    stage = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=cleanup,
        router=router,
        checkpointer=saver,
    )

    assert stage == "await_plan_approval"
    assert task.status == TaskStatus.AWAITING_PLAN_APPROVAL
    assert len(provider.requests) == 3
    assert len(db.approvals) == 1
    approval = next(iter(db.approvals.values()))
    assert approval.status == "pending"
    assert approval.decision is None
    assert approval.expires_at is not None
    assert sum(1 for e in db.events if e.event_type == "approval_requested") == 1

    # Simulate human decision persisted in PostgreSQL before resume_run executes
    approval.decision = "approved"
    approval.status = "approved"
    approval.decided_by = task.created_by
    approval.decided_at = datetime.now(UTC)

    resumed_stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=cleanup,
        router=router,
        checkpointer=saver,
        stop_after_plan=True,
    )

    assert resumed_stage == "planning_approved"
    assert task.status.value == TaskStatus.PLANNING_APPROVED.value
    assert task.current_stage == "planning_approved"
    assert approval.applied_at is not None
    # Investigation and planning LLM calls were NOT re-executed on resume
    assert len(provider.requests) == 3
    assert sum(1 for e in db.events if e.event_type == "approval_requested") == 1
    assert sum(1 for e in db.events if e.event_type == "plan_approved") == 1

    # Redelivered resume_run is idempotent
    second_resume = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        checkpointer=saver,
    )
    assert second_resume == "skipped_idempotent"


@pytest.mark.asyncio
async def test_reject_flow_resumes_to_cancelled_plan_rejected(tmp_path: Path) -> None:
    task, run, db = _seed_db()
    settings = _make_settings(tmp_path)
    redis = _InMemoryRedis()
    saver = MemorySaver()
    provider = _ScriptedLLMProvider([_understanding(), _draft(), _plan()])
    router = LLMRouter(
        settings, primary_provider=provider, daily_quota_store=InMemoryDailyQuotaStore()
    )

    await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=cleanup,
        router=router,
        checkpointer=saver,
    )

    approval = next(iter(db.approvals.values()))
    approval.decision = "rejected"
    approval.status = "rejected"
    approval.comment = "Out of scope"
    approval.decided_by = task.created_by
    approval.decided_at = datetime.now(UTC)

    await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        router=router,
        checkpointer=saver,
    )

    assert task.status == TaskStatus.CANCELLED
    assert task.failure_reason == "PLAN_REJECTED"
    assert run.status == TaskStatus.CANCELLED
    assert approval.applied_at is not None
    assert any(e.event_type == "plan_rejected" for e in db.events)


@pytest.mark.asyncio
async def test_revise_flow_generates_v2_and_pauses_with_new_approval(tmp_path: Path) -> None:
    task, run, db = _seed_db()
    settings = _make_settings(tmp_path)
    redis = _InMemoryRedis()
    saver = MemorySaver()
    plan_v1 = _plan("V1 objective")
    plan_v2 = _plan("V2 objective with extra edge case")
    provider = _ScriptedLLMProvider([_understanding(), _draft(), plan_v1, plan_v2])
    router = LLMRouter(
        settings, primary_provider=provider, daily_quota_store=InMemoryDailyQuotaStore()
    )

    await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=cleanup,
        router=router,
        checkpointer=saver,
    )

    approval_v1 = next(iter(db.approvals.values()))
    approval_v1.decision = "revision_requested"
    approval_v1.status = "revision_requested"
    approval_v1.comment = "Also cover negative limit"
    approval_v1.decided_by = task.created_by
    approval_v1.decided_at = datetime.now(UTC)

    resumed_stage = await run_resume_async(
        str(run.id),
        str(approval_v1.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=cleanup,
        router=router,
        checkpointer=saver,
    )

    assert resumed_stage == "await_plan_approval"
    assert task.status == TaskStatus.AWAITING_PLAN_APPROVAL
    assert approval_v1.applied_at is not None
    assert len(provider.requests) == 4
    v2_req = provider.requests[3]
    assert v2_req.node == "create_plan"
    assert "<UNTRUSTED_REVIEWER_FEEDBACK>" in v2_req.user_message
    assert "Also cover negative limit" in v2_req.user_message
    assert "<PREVIOUS_PLAN_DATA>" in v2_req.user_message

    assert len(db.approvals) == 2
    approval_v2 = [a for a in db.approvals.values() if a.id != approval_v1.id][0]
    assert approval_v2.plan_version == 2
    assert approval_v2.plan_hash == compute_plan_hash(plan_v2)
    assert approval_v2.status == "pending"

    # Now approve v2
    approval_v2.decision = "approved"
    approval_v2.status = "approved"
    approval_v2.decided_by = task.created_by
    approval_v2.decided_at = datetime.now(UTC)

    final_stage = await run_resume_async(
        str(run.id),
        str(approval_v2.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        router=router,
        checkpointer=saver,
        stop_after_plan=True,
    )
    assert final_stage == "planning_approved"
    assert task.status.value == TaskStatus.PLANNING_APPROVED.value


@pytest.mark.asyncio
async def test_sweeper_expires_overdue_approvals_and_retries_unapplied_decisions(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC)

    # 1. Expired pending approval
    task1, run1, db = _seed_db()
    task1.status = TaskStatus.AWAITING_PLAN_APPROVAL
    run1.status = TaskStatus.AWAITING_PLAN_APPROVAL
    expired_approval = Approval(
        id=uuid.uuid4(),
        run_id=run1.id,
        approval_type="plan_approval",
        status="pending",
        plan_version=1,
        plan_hash="a" * 64,
        expires_at=now - timedelta(minutes=5),
    )
    db.approvals[expired_approval.id] = expired_approval

    # 2. Decided approval missing applied_at after >30s (simulates crash between commit and enqueue)
    unapplied_approval = Approval(
        id=uuid.uuid4(),
        run_id=run1.id,
        approval_type="plan_approval",
        status="approved",
        decision="approved",
        plan_version=1,
        plan_hash="b" * 64,
        decided_by=task1.created_by,
        decided_at=now - timedelta(seconds=45),
        expires_at=now + timedelta(hours=23),
        applied_at=None,
    )
    db.approvals[unapplied_approval.id] = unapplied_approval

    enqueued: list[tuple[str, str]] = []
    summary = await sweep_approvals_async(
        settings=_make_settings(tmp_path),
        session_factory=db.session_factory(),
        enqueue_resume_fn=lambda r_id, a_id: enqueued.append((r_id, a_id)),
        now_fn=lambda: now,
    )

    assert summary == {"expired": 1, "reenqueued": 1}
    assert expired_approval.status == "expired"
    assert expired_approval.applied_at == now
    assert task1.status == TaskStatus.CANCELLED
    assert task1.failure_reason == "APPROVAL_EXPIRED"
    assert any(e.event_type == "approval_expired" for e in db.events)
    assert enqueued == [(str(run1.id), str(unapplied_approval.id))]
    assert any("FOR UPDATE" in sql and "SKIP LOCKED" in sql for sql in db.seen_sqls)


@pytest.mark.asyncio
async def test_require_approved_plan_guard_enforces_all_failure_modes(tmp_path: Path) -> None:
    _ = tmp_path
    now = datetime.now(UTC)
    task, run, db = _seed_db()
    plan = _plan()
    plan_hash = compute_plan_hash(plan)

    def _make_plan_artifact(version: int, *, content_hash: str | None = None) -> Artifact:
        meta = PlanArtifactMetadata(
            version=version,
            plan=plan,
            content_hash=content_hash or plan_hash,
            validation=PlanValidationResult(valid=True),
            commit_sha="c" * 40,
            revision_round=version - 1,
        ).model_dump(mode="json")
        return Artifact(
            id=uuid.uuid4(),
            run_id=run.id,
            artifact_type="implementation_plan",
            storage_key=f"db://plan/v{version}.json",
            artifact_metadata=meta,
            created_at=now + timedelta(seconds=version),
        )

    # 1. No plan / no approval
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="No implementation_plan"):
            await require_approved_plan(session, task.id, now=now)

    art_v1 = _make_plan_artifact(1)
    db.artifacts[art_v1.id] = art_v1
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="No approval record"):
            await require_approved_plan(session, task.id, now=now)

    # 2. Rejected approval
    appr_v1 = Approval(
        id=uuid.uuid4(),
        run_id=run.id,
        approval_type="plan_approval",
        status="rejected",
        decision="rejected",
        plan_artifact_id=art_v1.id,
        plan_version=1,
        plan_hash=plan_hash,
        decided_by=task.created_by,
        decided_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=23),
    )
    db.approvals[appr_v1.id] = appr_v1
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="not approved"):
            await require_approved_plan(session, task.id, now=now)

    # 3. Expired approval
    appr_v1.status = "approved"
    appr_v1.decision = "approved"
    appr_v1.expires_at = now - timedelta(seconds=1)
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="expired"):
            await require_approved_plan(session, task.id, now=now)

    # 4. Valid approval passes
    appr_v1.expires_at = now + timedelta(hours=23)
    async with db.session_factory()() as session:
        approved = await require_approved_plan(session, task.id, now=now)
        assert approved.id == art_v1.id

    # 5. Older version approved while newer version exists -> fails
    art_v2 = _make_plan_artifact(2)
    db.artifacts[art_v2.id] = art_v2
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="No approval record"):
            await require_approved_plan(session, task.id, now=now)

    # 6. Modified plan content (hash mismatch) -> fails
    appr_v2 = Approval(
        id=uuid.uuid4(),
        run_id=run.id,
        approval_type="plan_approval",
        status="approved",
        decision="approved",
        plan_artifact_id=art_v2.id,
        plan_version=2,
        plan_hash=plan_hash,
        decided_by=task.created_by,
        decided_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(hours=23),
    )
    db.approvals[appr_v2.id] = appr_v2
    art_v2.artifact_metadata = {
        **art_v2.artifact_metadata,
        "plan": {**art_v2.artifact_metadata["plan"], "summary": "Tampered summary"},
    }
    async with db.session_factory()() as session:
        with pytest.raises(PlanApprovalGuardError, match="hash mismatch"):
            await require_approved_plan(session, task.id, now=now)


def test_structural_graph_enforces_approval_gate_before_any_coding_node(tmp_path: Path) -> None:
    task, run, db = _seed_db()
    settings = _make_settings(tmp_path)
    provider = _ScriptedLLMProvider([])
    router = LLMRouter(
        settings, primary_provider=provider, daily_quota_store=InMemoryDailyQuotaStore()
    )
    audit = AuditRecorder(db.session_factory())

    async def _noop(*_args: Any, **_kwargs: Any) -> Any:
        return None

    ctx = WorkerExecutionContext(
        settings=settings,
        task_id=task.id,
        run_id=run.id,
        repository=db.repository,
        installation=db.installation,
        session_factory=db.session_factory(),
        redis_client=_InMemoryRedis(),  # type: ignore[arg-type]
        audit=audit,
        router=router,
        check_cancelled=_noop,
        ensure_checkout=_noop,
    )
    compiled = build_investigation_graph(ctx, stop_after_investigation=False)
    drawable = compiled.get_graph()

    adj: dict[str, set[str]] = {}
    for edge in drawable.edges:
        adj.setdefault(edge.source, set()).add(edge.target)

    # 1. Verify all Phase 5 coding nodes exist and require passing through await_plan_approval
    expected_coding_nodes = (
        "coding_entry",
        "create_sandbox",
        "inspect_files",
        "generate_edits",
        "validate_edits",
        "apply_edits",
        "inspect_diff",
        "static_checks",
        "finalize_coding",
        "detect_test_setup",
        "prepare_environment",
        "select_tests",
        "baseline_relevant_tests",
        "run_relevant_tests",
        "rerun_failed",
        "run_broad_tests",
        "aggregate_tests",
        "repair_decision",
        "repair",
        "review",
        "verify_review",
        "finalize_verification",
    )
    for required_node in expected_coding_nodes:
        assert required_node in drawable.nodes, f"Missing coding node {required_node!r}"

    coding_keywords = (
        "coding",
        "sandbox",
        "inspect_files",
        "inspect_diff",
        "generate_edits",
        "validate_edits",
        "apply_edits",
        "static_checks",
        "implement",
        "patch",
        "edit",
        "apply",
        "create_pr",
        "test",
        "repair",
        "review",
        "verification",
    )
    for node_id in drawable.nodes:
        lowered = node_id.lower()
        if any(kw in lowered for kw in coding_keywords):
            # Coding nodes must not be reachable without passing through await_plan_approval.
            queue: deque[str] = deque(["__start__"])
            visited: set[str] = set()
            while queue:
                curr = queue.popleft()
                if curr in visited or curr == "await_plan_approval":
                    continue
                visited.add(curr)
                assert curr != node_id, f"Coding node {node_id!r} reachable without approval"
                queue.extend(adj.get(curr, set()))

    # 2. Verify await_plan_approval is present, feeds coding_entry, and cannot be bypassed
    assert "await_plan_approval" in drawable.nodes
    assert "coding_entry" in adj.get("await_plan_approval", set())
    assert "await_plan_approval" in adj.get("validate_plan", set())
    assert "__end__" not in adj.get("create_plan", set())
