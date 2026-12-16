from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.models import (
    AgentEvent,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
)
from checkout.service import CheckoutReport, cleanup
from pydantic import SecretStr

from core.config import WorkerSettings
from llm.base import LLMRequest, LLMResponse, LLMUsage
from llm.rate_limit import InMemoryDailyQuotaStore
from llm.router import LLMRouter
from worker.celery_app import celery_app
from worker.runner import (
    PipelineResult,
    WorkerExecutionContext,
    cancel_flag_key,
    derive_celery_task_id,
    run_investigation_async,
)
from worker.tasks import run_investigation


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


class _FakeDB:
    """In-memory ORM store emulating Task, TaskRun, Repository, Events, and Tools."""

    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        repository: Repository,
        installation: GitHubInstallation,
    ) -> None:
        self.task = task
        self.run = run
        self.repository = repository
        self.installation = installation
        self.events: list[AgentEvent] = []
        self.tool_executions: list[ToolExecution] = []

    def session_factory(self) -> Any:
        db = self

        class _Session:
            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = datetime.now(UTC)
                if isinstance(obj, AgentEvent):
                    db.events.append(obj)
                elif isinstance(obj, ToolExecution):
                    db.tool_executions.append(obj)

            async def commit(self) -> None:
                return None

            async def execute(self, stmt: Any) -> Any:
                sql = str(stmt)

                class _Res:
                    def __init__(self, scalar: Any = None, row: Any = None) -> None:
                        self._scalar = scalar
                        self._row = row

                    def scalar_one_or_none(self) -> Any:
                        return self._scalar

                    def scalar_one(self) -> Any:
                        return self._scalar

                    def first(self) -> Any:
                        return self._row

                if "SELECT tasks.status" in sql:
                    return _Res(scalar=db.task.status)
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


def _make_settings(workspace_root: Path) -> WorkerSettings:
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("fake-groq-key"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=1,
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
        TASK_TOKEN_BUDGET=30000,
        LLM_REQUEST_TIMEOUT_SECONDS=60.0,
        CHECKOUT_WORKSPACE_ROOT=workspace_root,
    )


def _seed_entities(
    *,
    task_status: TaskStatus = TaskStatus.QUEUED,
    run_status: TaskStatus = TaskStatus.QUEUED,
    current_stage: str | None = "queued",
) -> tuple[Task, TaskRun, Repository, GitHubInstallation]:
    user_id = uuid.uuid4()
    inst_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    installation = GitHubInstallation(
        id=inst_id,
        user_id=user_id,
        installation_id=9001,
        permissions={"contents": "read", "issues": "read"},
    )
    repository = Repository(
        id=repo_id,
        installation_id=inst_id,
        github_repo_id=5001,
        owner="acme",
        name="widget",
        default_branch="main",
    )
    task = Task(
        id=task_id,
        repository_id=repo_id,
        issue_number=7,
        status=task_status,
        current_stage=current_stage,
        failure_reason=None,
        created_by=user_id,
        idempotency_key=f"idem-{task_id}",
    )
    run = TaskRun(
        id=run_id,
        task_id=task_id,
        status=run_status,
    )
    return task, run, repository, installation


class _DummyGitHub:
    async def get_repository(self, *_args: Any) -> Any:
        raise AssertionError("Should not be called in mocked checkout test")

    async def get_installation_token(self, *_args: Any) -> str:
        return "unused"


def _make_checkout_fn(workspace_root: Path) -> tuple[Any, list[str]]:
    calls: list[str] = []

    async def _fake_checkout(
        _gh: Any,
        *,
        unique_id: str,
        **_kwargs: Any,
    ) -> CheckoutReport:
        calls.append(unique_id)
        repo_dir = workspace_root / unique_id / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "README.md").write_text("demo", encoding="utf-8")
        return CheckoutReport(
            commit_sha="deadbeef" * 5,
            default_branch="main",
            file_count=1,
            size_bytes=4,
            detected_markers=["pyproject.toml"],
            detected_language="python",
            workspace_path=str(repo_dir),
        )

    return _fake_checkout, calls


def test_celery_task_configuration_uses_acks_late_and_run_derived_id() -> None:
    task_obj = celery_app.tasks["agent_worker.run_investigation"]
    assert task_obj.name == run_investigation.name
    assert task_obj.acks_late is True
    assert task_obj.reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert derive_celery_task_id("abc-123") == "run:abc-123"


@pytest.mark.asyncio
async def test_worker_happy_path_records_transitions_tools_llm_waits_and_cleans_up(
    tmp_path: Path,
) -> None:
    task, run, repo, inst = _seed_entities()
    db = _FakeDB(task=task, run=run, repository=repo, installation=inst)
    redis = _InMemoryRedis()
    settings = _make_settings(tmp_path)
    checkout_fn, checkout_calls = _make_checkout_fn(tmp_path)

    class _FakeLLM:
        async def generate(self, _request: LLMRequest) -> LLMResponse:
            return LLMResponse(
                text="ok",
                parsed=None,
                usage=LLMUsage(
                    input_tokens=10,
                    output_tokens=20,
                    reasoning_tokens=5,
                    total_tokens=30,
                ),
                latency_ms=15.0,
                provider="groq",
                model="openai/gpt-oss-120b",
                finish_reason="stop",
            )

    now = [100.0]

    def _clock() -> float:
        return now[0]

    async def _sleep(seconds: float) -> None:
        now[0] += seconds

    async def _on_llm(payload: dict[str, Any]) -> None:
        from worker.audit import AuditRecorder

        await AuditRecorder(db.session_factory()).record_llm_call(run.id, payload)

    async def _on_wait(payload: dict[str, Any]) -> None:
        from worker.audit import AuditRecorder

        await AuditRecorder(db.session_factory()).record_rate_limit_wait(run.id, payload)

    router = LLMRouter(
        settings,
        primary_provider=_FakeLLM(),
        daily_quota_store=InMemoryDailyQuotaStore(),
        sleep=_sleep,
        clock=_clock,
        on_llm_call=_on_llm,
        on_rate_limit_wait=_on_wait,
    )

    async def _pipeline(ctx: WorkerExecutionContext) -> PipelineResult:
        req = LLMRequest(
            task_id=str(ctx.task_id),
            run_id=str(ctx.run_id),
            node="understand_issue",
            system_message="SECRET_SYSTEM_PROMPT",
            user_message="SECRET_USER_PROMPT",
            max_output_tokens=100,
        )
        # First call fits RPM=1; second immediate call waits for 60s RPM window -> emits wait event
        await ctx.router.generate(req)
        await ctx.router.generate(req)
        return PipelineResult(current_stage="investigation_complete")

    outcome = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGitHub(),
        checkout_fn=checkout_fn,
        cleanup_fn=cleanup,
        pipeline_fn=_pipeline,
        router=router,
    )

    assert outcome == "investigation_complete"
    assert task.status == TaskStatus.ANALYZING
    assert task.current_stage == "investigation_complete"
    assert run.status == TaskStatus.ANALYZING
    assert len(checkout_calls) == 1
    assert not (tmp_path / str(run.id)).exists()

    event_types = [e.event_type for e in db.events]
    assert "node_transition" in event_types
    assert "llm_call" in event_types
    assert "llm_rate_limit_wait" in event_types

    llm_events = [e for e in db.events if e.event_type == "llm_call"]
    assert len(llm_events) == 2
    assert llm_events[0].payload["node"] == "understand_issue"
    assert llm_events[0].payload["model"] == "openai/gpt-oss-120b"
    assert llm_events[0].payload["total_tokens"] == 30
    assert llm_events[0].payload["latency_ms"] >= 0.0
    assert "SECRET_SYSTEM_PROMPT" not in repr(db.events)
    assert "SECRET_USER_PROMPT" not in repr(db.events)

    wait_events = [e for e in db.events if e.event_type == "llm_rate_limit_wait"]
    assert len(wait_events) == 1
    assert wait_events[0].payload["limit_kind"] == "rpm_window"
    assert wait_events[0].payload["wait_seconds"] == 60.0

    assert [t.tool_name for t in db.tool_executions] == [
        "checkout_repository",
        "cleanup_workspace",
    ]
    assert all(t.status == "succeeded" for t in db.tool_executions)


@pytest.mark.asyncio
async def test_worker_idempotent_redelivery_skips_already_finished_run(tmp_path: Path) -> None:
    task, run, repo, inst = _seed_entities(
        task_status=TaskStatus.ANALYZING,
        run_status=TaskStatus.ANALYZING,
        current_stage="investigation_complete",
    )
    db = _FakeDB(task=task, run=run, repository=repo, installation=inst)
    redis = _InMemoryRedis()
    settings = _make_settings(tmp_path)
    checkout_fn, checkout_calls = _make_checkout_fn(tmp_path)

    outcome = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGitHub(),
        checkout_fn=checkout_fn,
        cleanup_fn=cleanup,
    )

    assert outcome == "skipped_idempotent"
    assert checkout_calls == []
    assert db.events == []
    assert db.tool_executions == []


@pytest.mark.asyncio
async def test_worker_cancellation_between_nodes_stops_and_cleans_workspace(
    tmp_path: Path,
) -> None:
    task, run, repo, inst = _seed_entities()
    db = _FakeDB(task=task, run=run, repository=repo, installation=inst)
    redis = _InMemoryRedis()
    settings = _make_settings(tmp_path)
    checkout_fn, _ = _make_checkout_fn(tmp_path)
    reached_second_step = False

    async def _cancelling_pipeline(ctx: WorkerExecutionContext) -> PipelineResult:
        nonlocal reached_second_step
        await ctx.check_cancelled("node_1")
        # Simulate POST /api/v1/tasks/{id}/cancel setting the Redis flag mid-run.
        await redis.set(cancel_flag_key(ctx.task_id), "1")
        await ctx.check_cancelled("node_2")
        reached_second_step = True
        return PipelineResult(current_stage="investigation_complete")

    outcome = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGitHub(),
        checkout_fn=checkout_fn,
        cleanup_fn=cleanup,
        pipeline_fn=_cancelling_pipeline,
    )

    assert outcome == "cancelled"
    assert reached_second_step is False
    assert task.status == TaskStatus.CANCELLED
    assert task.failure_reason == "cancelled_by_user"
    assert run.status == TaskStatus.CANCELLED
    assert run.completed_at is not None
    assert not (tmp_path / str(run.id)).exists()
    assert any(e.event_type == "task_cancelled" for e in db.events)
    assert any(t.tool_name == "cleanup_workspace" for t in db.tool_executions)


@pytest.mark.asyncio
async def test_worker_cleans_up_workspace_and_marks_failed_on_error(tmp_path: Path) -> None:
    task, run, repo, inst = _seed_entities()
    db = _FakeDB(task=task, run=run, repository=repo, installation=inst)
    redis = _InMemoryRedis()
    settings = _make_settings(tmp_path)
    checkout_fn, _ = _make_checkout_fn(tmp_path)

    async def _failing_pipeline(_ctx: WorkerExecutionContext) -> PipelineResult:
        raise RuntimeError("boom during investigation")

    outcome = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGitHub(),
        checkout_fn=checkout_fn,
        cleanup_fn=cleanup,
        pipeline_fn=_failing_pipeline,
    )

    assert outcome == "failed"
    assert task.status == TaskStatus.FAILED
    assert task.failure_reason == "RuntimeError"
    assert task.current_stage == "analyzing"
    assert run.status == TaskStatus.FAILED
    assert run.completed_at is not None
    assert not (tmp_path / str(run.id)).exists()
    assert any(e.event_type == "run_failed" for e in db.events)
    assert any(t.tool_name == "cleanup_workspace" for t in db.tool_executions)
