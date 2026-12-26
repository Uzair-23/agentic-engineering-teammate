from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import structlog
from app.models import Approval, GitHubInstallation, Repository, Task, TaskRun, TaskStatus
from checkout.service import CheckoutGitHubClient, CheckoutReport, checkout_repository, cleanup
from github_client import GitHubClient, GitHubClientConfig
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.config import ConfigurationError, WorkerSettings, load_worker_settings
from graphs.investigation import (
    resume_plan_approval_pipeline,
    run_stage_b_investigation_pipeline,
)
from llm import (
    BudgetExceededError,
    LLMRouter,
    RateLimitExceededError,
    RedisDailyQuotaStore,
    create_router,
)
from tools.sandbox_client import SandboxClient, SandboxClientError, SandboxTimeoutError
from worker.audit import AuditRecorder

_LOGGER = structlog.get_logger("agent_worker.worker.runner")

_TERMINAL_STATUSES = frozenset({TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED})
_INVESTIGATION_DONE_STAGES = frozenset(
    {
        "investigation_complete",
        "plan_validated",
        "await_plan_approval",
        "planning_approved",
        "needs_clarification",
    }
)
_LOCK_TTL_SECONDS = 3600


def derive_celery_task_id(run_id: UUID | str) -> str:
    """Deterministically derive the Celery task ID from a TaskRun ID."""
    return f"run:{run_id}"


def derive_resume_celery_task_id(approval_id: UUID | str) -> str:
    """Deterministically derive the Celery task ID for an approval resume."""
    return f"resume:{approval_id}"


def cancel_flag_key(task_id: UUID | str) -> str:
    """Return the Redis key used to signal cancellation for a task."""
    return f"task:cancel:{task_id}"


def run_lock_key(run_id: UUID | str) -> str:
    """Return the Redis key preventing concurrent execution of the same run."""
    return f"lock:run:{run_id}"


class TaskCancelledError(Exception):
    """Raised when cancellation is detected before a node boundary."""

    def __init__(self, task_id: UUID, stage: str | None) -> None:
        self.task_id = task_id
        self.stage = stage
        super().__init__(f"Task {task_id} was cancelled at stage {stage!r}")


class WorkerStageError(RuntimeError):
    """Error raised with explicit failure_reason and stage for DB persistence."""

    def __init__(self, message: str, *, failure_reason: str, stage: str) -> None:
        self.failure_reason = failure_reason
        self.stage = stage
        super().__init__(message)


@dataclass(frozen=True)
class PipelineResult:
    """Outcome emitted by the worker investigation/planning pipeline."""

    current_stage: Literal[
        "investigation_complete",
        "plan_validated",
        "await_plan_approval",
        "planning_approved",
        "coding_complete",
        "aggregate_tests",
        "ready_for_review",
        "needs_human_review",
        "needs_clarification",
        "await_final_review",
        "pr_created",
        "pr_retry_available",
    ]
    task_status: TaskStatus = TaskStatus.ANALYZING
    failure_reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkerExecutionContext:
    """Runtime handles passed into investigation nodes / Stage B graph."""

    settings: WorkerSettings
    task_id: UUID
    run_id: UUID
    repository: Repository
    installation: GitHubInstallation
    session_factory: async_sessionmaker[AsyncSession]
    redis_client: Redis
    audit: AuditRecorder
    router: LLMRouter
    check_cancelled: Callable[[str], Awaitable[None]]
    ensure_checkout: Callable[[], Awaitable[CheckoutReport]]
    checkout_report: CheckoutReport | None = None
    current_stage: str = "analyzing"
    sandbox_client: SandboxClient | None = None
    active_sandbox_run_id: str | None = None
    github_write_client: GitHubClient | None = None
    publish_sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep


CheckoutFn = Callable[..., Awaitable[CheckoutReport]]
CleanupFn = Callable[..., None]
PipelineFn = Callable[[WorkerExecutionContext], Awaitable[PipelineResult]]


async def default_stage_a_pipeline(ctx: WorkerExecutionContext) -> PipelineResult:
    """Stage A bounded pipeline placeholder (kept for Stage A verification)."""
    await ctx.check_cancelled("stage_a_verify_checkout")
    report = await ctx.ensure_checkout()
    await ctx.audit.record_node_transition(
        ctx.run_id,
        node="stage_a_verify_checkout",
        from_stage="checkout",
        to_stage="investigation_complete",
        status=TaskStatus.ANALYZING.value,
    )
    return PipelineResult(
        current_stage="investigation_complete",
        details={"commit_sha": report.commit_sha},
    )


def _build_github_client(settings: WorkerSettings) -> GitHubClient:
    if settings.GITHUB_APP_ID is None or settings.GITHUB_APP_PRIVATE_KEY_PATH is None:
        raise WorkerStageError(
            "GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH must be configured for checkout",
            failure_reason="configuration_error",
            stage="checkout",
        )
    return GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            api_base_url=settings.GITHUB_API_BASE_URL,
            write_enabled=settings.GITHUB_WRITE_ENABLED,
        )
    )


async def _is_cancelled(
    task_id: UUID,
    *,
    redis_client: Redis,
    session_factory: async_sessionmaker[AsyncSession],
) -> bool:
    flag = await redis_client.get(cancel_flag_key(task_id))
    if flag:
        return True
    async with session_factory() as session:
        status_val = (
            await session.execute(select(Task.status).where(Task.id == task_id))
        ).scalar_one_or_none()
    return bool(status_val == TaskStatus.CANCELLED)


async def _mark_cancelled(
    task_id: UUID,
    run_id: UUID,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    audit: AuditRecorder,
    stage: str | None,
) -> None:
    now = datetime.now(UTC)
    async with session_factory() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
        run = (
            await session.execute(select(TaskRun).where(TaskRun.id == run_id))
        ).scalar_one_or_none()
        if task is not None:
            task.status = TaskStatus.CANCELLED
            task.failure_reason = "cancelled_by_user"
            if stage and not task.current_stage:
                task.current_stage = stage
        if run is not None:
            run.status = TaskStatus.CANCELLED
            if run.completed_at is None:
                run.completed_at = now
        await session.commit()

    await audit.record_event(
        run_id,
        agent="worker",
        event_type="task_cancelled",
        payload={
            "task_id": str(task_id),
            "run_id": str(run_id),
            "stage": stage,
        },
    )


async def run_investigation_async(
    task_id: str,
    run_id: str,
    *,
    settings: WorkerSettings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis_client: Redis | None = None,
    github_client: CheckoutGitHubClient | None = None,
    checkout_fn: CheckoutFn = checkout_repository,
    cleanup_fn: CleanupFn = cleanup,
    pipeline_fn: PipelineFn = run_stage_b_investigation_pipeline,
    router: LLMRouter | None = None,
    checkpointer: Any = None,
    stop_after_investigation: bool = False,
) -> str:
    """Execute one idempotent investigation run with audit logging and workspace cleanup."""
    resolved_settings = settings if settings is not None else load_worker_settings()
    task_uuid = UUID(task_id)
    run_uuid = UUID(run_id)

    owns_engine = session_factory is None
    if session_factory is None:
        engine = create_async_engine(resolved_settings.require_database_url(), pool_pre_ping=True)
        resolved_session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    else:
        engine = None
        resolved_session_factory = session_factory

    owns_redis = redis_client is None
    if redis_client is None:
        broker_url = resolved_settings.resolved_broker_url()
        resolved_redis: Redis = Redis.from_url(
            broker_url,
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
    else:
        resolved_redis = redis_client

    owns_github = False
    resolved_github: CheckoutGitHubClient | None = github_client

    lock_key = run_lock_key(run_uuid)
    lock_acquired = False
    run_dir: Path | None = None
    audit = AuditRecorder(resolved_session_factory, redis_client=resolved_redis)
    current_stage = "analyzing"
    ctx: WorkerExecutionContext | None = None

    try:
        lock_acquired = bool(await resolved_redis.set(lock_key, "1", nx=True, ex=_LOCK_TTL_SECONDS))
        if not lock_acquired:
            _LOGGER.info("run_duplicate_locked", task_id=str(task_uuid), run_id=str(run_uuid))
            return "skipped_locked"

        async with resolved_session_factory() as session:
            task = (
                await session.execute(select(Task).where(Task.id == task_uuid))
            ).scalar_one_or_none()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == run_uuid))
            ).scalar_one_or_none()
            if task is None or run is None or run.task_id != task.id:
                raise WorkerStageError(
                    f"Task {task_uuid} or TaskRun {run_uuid} not found",
                    failure_reason="task_not_found",
                    stage="startup",
                )

            if (
                run.status in _TERMINAL_STATUSES
                or task.status in _TERMINAL_STATUSES
                or task.status in {TaskStatus.AWAITING_PLAN_APPROVAL, TaskStatus.PLANNING_APPROVED}
                or task.current_stage in _INVESTIGATION_DONE_STAGES
            ):
                _LOGGER.info(
                    "run_idempotent_skip",
                    task_id=str(task_uuid),
                    run_id=str(run_uuid),
                    task_status=task.status.value,
                    run_status=run.status.value,
                    current_stage=task.current_stage,
                )
                return "skipped_idempotent"

            repo_row = (
                await session.execute(
                    select(Repository, GitHubInstallation)
                    .join(
                        GitHubInstallation,
                        Repository.installation_id == GitHubInstallation.id,
                    )
                    .where(Repository.id == task.repository_id)
                )
            ).first()
            if repo_row is None:
                raise WorkerStageError(
                    f"Repository {task.repository_id} or installation missing",
                    failure_reason="repository_not_found",
                    stage="startup",
                )
            repository, installation = repo_row[0], repo_row[1]

            if await _is_cancelled(
                task_uuid,
                redis_client=resolved_redis,
                session_factory=resolved_session_factory,
            ):
                raise TaskCancelledError(task_uuid, task.current_stage)

            previous_stage = task.current_stage
            task.status = TaskStatus.ANALYZING
            task.current_stage = "analyzing"
            run.status = TaskStatus.ANALYZING
            if run.started_at is None:
                run.started_at = datetime.now(UTC)
            await session.commit()

        await audit.record_node_transition(
            run_uuid,
            node="worker_start",
            from_stage=previous_stage,
            to_stage="analyzing",
            status=TaskStatus.ANALYZING.value,
        )

        async def _check_cancelled(stage_name: str) -> None:
            if await _is_cancelled(
                task_uuid,
                redis_client=resolved_redis,
                session_factory=resolved_session_factory,
            ):
                raise TaskCancelledError(task_uuid, stage_name)

        checkout_report_holder: list[CheckoutReport | None] = [None]

        async def _ensure_checkout() -> CheckoutReport:
            nonlocal current_stage, owns_github, resolved_github, run_dir
            existing = checkout_report_holder[0]
            if existing is not None and Path(existing.workspace_path).is_dir():
                return existing

            await _check_cancelled("checkout")
            current_stage = "checkout"
            await audit.record_node_transition(
                run_uuid,
                node="checkout",
                from_stage="analyzing",
                to_stage="checkout",
                status=TaskStatus.ANALYZING.value,
            )

            if resolved_github is None:
                resolved_github = _build_github_client(resolved_settings)
                owns_github = True

            candidate_run_dir = resolved_settings.CHECKOUT_WORKSPACE_ROOT / str(run_uuid)
            if candidate_run_dir.exists() or candidate_run_dir.is_symlink():
                cleanup_fn(
                    candidate_run_dir,
                    workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                )
            run_dir = candidate_run_dir

            checkout_started = time.perf_counter()
            try:
                report = await checkout_fn(
                    resolved_github,
                    installation_id=installation.installation_id,
                    owner=repository.owner,
                    name=repository.name,
                    workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                    repo_max_size_mb=resolved_settings.REPO_MAX_SIZE_MB,
                    repo_max_file_count=resolved_settings.REPO_MAX_FILE_COUNT,
                    timeout_seconds=resolved_settings.CHECKOUT_TIMEOUT_SECONDS,
                    unique_id=str(run_uuid),
                )
            except Exception as exc:
                duration_ms = int((time.perf_counter() - checkout_started) * 1000)
                await audit.record_tool_execution(
                    run_uuid,
                    tool_name="checkout_repository",
                    input_summary={
                        "owner": repository.owner,
                        "name": repository.name,
                        "unique_id": str(run_uuid),
                    },
                    status="failed",
                    duration_ms=duration_ms,
                )
                raise WorkerStageError(
                    f"Checkout failed: {type(exc).__name__}",
                    failure_reason=type(exc).__name__,
                    stage="checkout",
                ) from exc

            checkout_ms = int((time.perf_counter() - checkout_started) * 1000)
            run_dir = Path(report.workspace_path).parent
            await audit.record_tool_execution(
                run_uuid,
                tool_name="checkout_repository",
                input_summary={
                    "owner": repository.owner,
                    "name": repository.name,
                    "commit_sha": report.commit_sha,
                },
                status="succeeded",
                duration_ms=checkout_ms,
            )
            checkout_report_holder[0] = report
            if ctx is not None:
                ctx.checkout_report = report
            return report

        if router is not None:
            resolved_router = router
        else:

            async def _on_llm(payload: dict[str, Any]) -> None:
                await audit.record_llm_call(run_uuid, payload)

            async def _on_wait(payload: dict[str, Any]) -> None:
                await audit.record_rate_limit_wait(run_uuid, payload)

            resolved_router = create_router(
                resolved_settings,
                daily_quota_store=RedisDailyQuotaStore(resolved_redis),
                on_llm_call=_on_llm,
                on_rate_limit_wait=_on_wait,
            )

        ctx = WorkerExecutionContext(
            settings=resolved_settings,
            task_id=task_uuid,
            run_id=run_uuid,
            repository=repository,
            installation=installation,
            session_factory=resolved_session_factory,
            redis_client=resolved_redis,
            audit=audit,
            router=resolved_router,
            check_cancelled=_check_cancelled,
            ensure_checkout=_ensure_checkout,
        )
        if pipeline_fn is not run_stage_b_investigation_pipeline:
            await _ensure_checkout()
            await _check_cancelled("investigate")
            current_stage = "analyzing"
            ctx.current_stage = "analyzing"
            result = await pipeline_fn(ctx)
        else:
            result = await run_stage_b_investigation_pipeline(
                ctx,
                checkpointer=checkpointer,
                stop_after_investigation=stop_after_investigation,
            )
        await _check_cancelled(result.current_stage)

        async with resolved_session_factory() as session:
            task = (await session.execute(select(Task).where(Task.id == task_uuid))).scalar_one()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == run_uuid))
            ).scalar_one()
            task.status = result.task_status
            task.current_stage = result.current_stage
            if result.failure_reason is not None:
                task.failure_reason = result.failure_reason
            run.status = result.task_status
            if result.task_status in _TERMINAL_STATUSES and run.completed_at is None:
                run.completed_at = datetime.now(UTC)
            await session.commit()

        await audit.record_node_transition(
            run_uuid,
            node="finalize",
            from_stage=current_stage,
            to_stage=result.current_stage,
            status=result.task_status.value,
        )
        return result.current_stage

    except TaskCancelledError as exc:
        await _mark_cancelled(
            task_uuid,
            run_uuid,
            session_factory=resolved_session_factory,
            audit=audit,
            stage=exc.stage,
        )
        return "cancelled"

    except Exception as exc:
        if isinstance(exc, BudgetExceededError):
            failure_reason = "BUDGET_EXHAUSTED"
        elif isinstance(exc, RateLimitExceededError):
            failure_reason = f"RATE_LIMIT_{exc.limit_kind.upper()}"
        elif isinstance(exc, SandboxTimeoutError):
            failure_reason = "SANDBOX_TIMEOUT"
        elif isinstance(exc, SandboxClientError):
            failure_reason = "SANDBOX_ERROR"
        else:
            failure_reason = getattr(exc, "failure_reason", None) or (
                "configuration_error" if isinstance(exc, ConfigurationError) else type(exc).__name__
            )
        failed_stage = getattr(exc, "stage", None) or (
            ctx.current_stage if ctx is not None else current_stage
        )
        _LOGGER.warning(
            "run_investigation_failed",
            task_id=str(task_uuid),
            run_id=str(run_uuid),
            stage=failed_stage,
            failure_reason=failure_reason,
        )
        async with resolved_session_factory() as session:
            task = (
                await session.execute(select(Task).where(Task.id == task_uuid))
            ).scalar_one_or_none()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == run_uuid))
            ).scalar_one_or_none()
            if task is not None and task.status not in _TERMINAL_STATUSES:
                task.status = TaskStatus.FAILED
                task.failure_reason = failure_reason
                task.current_stage = failed_stage
            if run is not None and run.status not in _TERMINAL_STATUSES:
                run.status = TaskStatus.FAILED
                run.completed_at = datetime.now(UTC)
            await session.commit()

        failed_payload: dict[str, Any] = {
            "task_id": str(task_uuid),
            "run_id": str(run_uuid),
            "stage": failed_stage,
            "failure_reason": failure_reason,
        }
        if isinstance(exc, RateLimitExceededError):
            failed_payload["limit_kind"] = exc.limit_kind
            if exc.wait_seconds is not None:
                failed_payload["wait_seconds"] = exc.wait_seconds
        await audit.record_event(
            run_uuid,
            agent="worker",
            event_type="run_failed",
            payload=failed_payload,
        )
        return "failed"

    finally:
        candidate_dir = (
            run_dir
            if run_dir is not None
            else (resolved_settings.CHECKOUT_WORKSPACE_ROOT / str(run_uuid))
        )
        if candidate_dir.exists() or candidate_dir.is_symlink():
            cleanup_started = time.perf_counter()
            try:
                cleanup_fn(
                    candidate_dir,
                    workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                )
                cleanup_status = "succeeded"
            except Exception as exc:
                cleanup_status = "failed"
                _LOGGER.warning(
                    "workspace_cleanup_failed",
                    run_id=str(run_uuid),
                    error_type=type(exc).__name__,
                )
            cleanup_ms = int((time.perf_counter() - cleanup_started) * 1000)
            try:
                await audit.record_tool_execution(
                    run_uuid,
                    tool_name="cleanup_workspace",
                    input_summary={"unique_id": str(run_uuid)},
                    status=cleanup_status,
                    duration_ms=cleanup_ms,
                )
            except Exception:
                _LOGGER.warning("cleanup_audit_record_failed", run_id=str(run_uuid))

        if lock_acquired:
            try:
                await resolved_redis.delete(lock_key)
            except Exception:
                _LOGGER.warning("run_lock_release_failed", run_id=str(run_uuid))

        if owns_github and isinstance(resolved_github, GitHubClient):
            await resolved_github.aclose()
        if owns_redis:
            await resolved_redis.aclose()
        if owns_engine and engine is not None:
            await engine.dispose()


async def run_resume_async(
    run_id: str,
    approval_id: str,
    *,
    settings: WorkerSettings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis_client: Redis | None = None,
    github_client: CheckoutGitHubClient | None = None,
    checkout_fn: CheckoutFn = checkout_repository,
    cleanup_fn: CleanupFn = cleanup,
    router: LLMRouter | None = None,
    checkpointer: Any = None,
    sandbox_client: SandboxClient | None = None,
    github_write_client: GitHubClient | None = None,
    publish_sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    on_before_node: Callable[[str], Awaitable[None]] | None = None,
    stop_after_plan: bool = False,
    stop_after_coding: bool = False,
    stop_after_tests: bool = False,
) -> str:
    """Resume a paused run using the persisted Approval row as source of truth."""
    resolved_settings = settings if settings is not None else load_worker_settings()
    run_uuid = UUID(run_id)
    approval_uuid = UUID(approval_id)

    owns_engine = session_factory is None
    if session_factory is None:
        engine = create_async_engine(resolved_settings.require_database_url(), pool_pre_ping=True)
        resolved_session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    else:
        engine = None
        resolved_session_factory = session_factory

    owns_redis = redis_client is None
    if redis_client is None:
        resolved_redis: Redis = Redis.from_url(
            resolved_settings.resolved_broker_url(),
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
        )
    else:
        resolved_redis = redis_client

    owns_github = False
    resolved_github: CheckoutGitHubClient | None = github_client
    owns_sandbox_client = False
    resolved_sandbox_client: SandboxClient | None = sandbox_client
    lock_key = run_lock_key(run_uuid)
    lock_acquired = False
    run_dir: Path | None = None
    audit = AuditRecorder(resolved_session_factory, redis_client=resolved_redis)
    task_uuid: UUID | None = None
    ctx: WorkerExecutionContext | None = None
    current_stage = "await_plan_approval"

    try:
        lock_acquired = bool(await resolved_redis.set(lock_key, "1", nx=True, ex=_LOCK_TTL_SECONDS))
        if not lock_acquired:
            _LOGGER.info("resume_duplicate_locked", run_id=str(run_uuid), approval_id=approval_id)
            return "skipped_locked"

        async with resolved_session_factory() as session:
            approval = (
                await session.execute(select(Approval).where(Approval.id == approval_uuid))
            ).scalar_one_or_none()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == run_uuid))
            ).scalar_one_or_none()
            if approval is None or run is None or approval.run_id != run.id:
                raise WorkerStageError(
                    f"Approval {approval_uuid} or TaskRun {run_uuid} not found",
                    failure_reason="approval_not_found",
                    stage="await_plan_approval",
                )
            task = (
                await session.execute(select(Task).where(Task.id == run.task_id))
            ).scalar_one_or_none()
            if task is None:
                raise WorkerStageError(
                    f"Task {run.task_id} not found",
                    failure_reason="task_not_found",
                    stage="await_plan_approval",
                )
            task_uuid = task.id

            is_pr_retry = (
                approval.approval_type == "final_review"
                and approval.decision == "approved"
                and task.status == TaskStatus.CREATING_PR
                and task.current_stage == "pr_retry_available"
            )
            if (approval.applied_at is not None and not is_pr_retry) or (
                task.status in _TERMINAL_STATUSES
            ):
                _LOGGER.info(
                    "resume_idempotent_skip",
                    task_id=str(task.id),
                    run_id=str(run.id),
                    approval_id=str(approval.id),
                    task_status=task.status.value,
                )
                return "skipped_idempotent"

            if approval.decision is None:
                _LOGGER.info(
                    "resume_pending_decision_skip",
                    task_id=str(task.id),
                    run_id=str(run.id),
                    approval_id=str(approval.id),
                )
                return "skipped_pending"

            approval_decision_value = approval.decision
            current_stage = (
                "await_final_review"
                if approval.approval_type == "final_review"
                else "await_plan_approval"
            )

            repo_row = (
                await session.execute(
                    select(Repository, GitHubInstallation)
                    .join(
                        GitHubInstallation,
                        Repository.installation_id == GitHubInstallation.id,
                    )
                    .where(Repository.id == task.repository_id)
                )
            ).first()
            if repo_row is None:
                raise WorkerStageError(
                    f"Repository {task.repository_id} or installation missing",
                    failure_reason="repository_not_found",
                    stage="await_plan_approval",
                )
            repository, installation = repo_row[0], repo_row[1]

        if await _is_cancelled(
            task_uuid,
            redis_client=resolved_redis,
            session_factory=resolved_session_factory,
        ):
            raise TaskCancelledError(task_uuid, "await_plan_approval")

        async def _check_cancelled(stage_name: str) -> None:
            if await _is_cancelled(
                task_uuid,
                redis_client=resolved_redis,
                session_factory=resolved_session_factory,
            ):
                raise TaskCancelledError(task_uuid, stage_name)

        checkout_report_holder: list[CheckoutReport | None] = [None]

        async def _ensure_checkout() -> CheckoutReport:
            nonlocal owns_github, resolved_github, run_dir
            existing = checkout_report_holder[0]
            if existing is not None and Path(existing.workspace_path).is_dir():
                return existing

            await _check_cancelled("checkout")
            if resolved_github is None:
                resolved_github = _build_github_client(resolved_settings)
                owns_github = True

            candidate_run_dir = resolved_settings.CHECKOUT_WORKSPACE_ROOT / str(run_uuid)
            if candidate_run_dir.exists() or candidate_dir_is_link(candidate_run_dir):
                cleanup_fn(
                    candidate_run_dir,
                    workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                )
            run_dir = candidate_run_dir
            report = await checkout_fn(
                resolved_github,
                installation_id=installation.installation_id,
                owner=repository.owner,
                name=repository.name,
                workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                repo_max_size_mb=resolved_settings.REPO_MAX_SIZE_MB,
                repo_max_file_count=resolved_settings.REPO_MAX_FILE_COUNT,
                timeout_seconds=resolved_settings.CHECKOUT_TIMEOUT_SECONDS,
                unique_id=str(run_uuid),
            )
            run_dir = Path(report.workspace_path).parent
            checkout_report_holder[0] = report
            if ctx is not None:
                ctx.checkout_report = report
            return report

        if router is not None:
            resolved_router = router
        else:

            async def _on_llm(payload: dict[str, Any]) -> None:
                await audit.record_llm_call(run_uuid, payload)

            async def _on_wait(payload: dict[str, Any]) -> None:
                await audit.record_rate_limit_wait(run_uuid, payload)

            resolved_router = create_router(
                resolved_settings,
                daily_quota_store=RedisDailyQuotaStore(resolved_redis),
                on_llm_call=_on_llm,
                on_rate_limit_wait=_on_wait,
            )

        if (
            resolved_sandbox_client is None
            and approval_decision_value == "approved"
            and not stop_after_plan
        ):
            sb_url, sb_token = resolved_settings.require_sandbox_client_config()
            resolved_sandbox_client = SandboxClient(
                base_url=sb_url,
                api_token=sb_token,
                timeout_seconds=resolved_settings.SANDBOX_CLIENT_TIMEOUT_SECONDS,
                audit=audit,
                db_run_id=run_uuid,
            )
            owns_sandbox_client = True

        ctx = WorkerExecutionContext(
            settings=resolved_settings,
            task_id=task_uuid,
            run_id=run_uuid,
            repository=repository,
            installation=installation,
            session_factory=resolved_session_factory,
            redis_client=resolved_redis,
            audit=audit,
            router=resolved_router,
            check_cancelled=_check_cancelled,
            ensure_checkout=_ensure_checkout,
            current_stage=current_stage,
            sandbox_client=resolved_sandbox_client,
            github_write_client=github_write_client,
            publish_sleep_fn=publish_sleep_fn or asyncio.sleep,
        )
        result = await resume_plan_approval_pipeline(
            ctx,
            approval_id=approval_uuid,
            checkpointer=checkpointer,
            on_before_node=on_before_node,
            stop_after_plan=stop_after_plan,
            stop_after_coding=stop_after_coding,
            stop_after_tests=stop_after_tests,
        )
        return result.current_stage

    except TaskCancelledError as exc:
        if task_uuid is not None:
            await _mark_cancelled(
                task_uuid,
                run_uuid,
                session_factory=resolved_session_factory,
                audit=audit,
                stage=exc.stage,
            )
        return "cancelled"

    except Exception as exc:
        if isinstance(exc, BudgetExceededError):
            failure_reason = "BUDGET_EXHAUSTED"
        elif isinstance(exc, RateLimitExceededError):
            failure_reason = f"RATE_LIMIT_{exc.limit_kind.upper()}"
        elif isinstance(exc, SandboxTimeoutError):
            failure_reason = "SANDBOX_TIMEOUT"
        elif isinstance(exc, SandboxClientError):
            failure_reason = "SANDBOX_ERROR"
        else:
            failure_reason = getattr(exc, "failure_reason", None) or (
                "configuration_error" if isinstance(exc, ConfigurationError) else type(exc).__name__
            )
        failed_stage = getattr(exc, "stage", None) or (
            ctx.current_stage if ctx is not None else current_stage
        )
        _LOGGER.warning(
            "resume_run_failed",
            run_id=str(run_uuid),
            approval_id=approval_id,
            stage=failed_stage,
            failure_reason=failure_reason,
        )
        if task_uuid is not None:
            async with resolved_session_factory() as session:
                task = (
                    await session.execute(select(Task).where(Task.id == task_uuid))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == run_uuid))
                ).scalar_one_or_none()
                if task is not None and task.status not in _TERMINAL_STATUSES:
                    task.status = TaskStatus.FAILED
                    task.failure_reason = failure_reason
                    task.current_stage = failed_stage
                if run is not None and run.status not in _TERMINAL_STATUSES:
                    run.status = TaskStatus.FAILED
                    run.completed_at = datetime.now(UTC)
                await session.commit()
            await audit.record_event(
                run_uuid,
                agent="worker",
                event_type="run_failed",
                payload={
                    "task_id": str(task_uuid),
                    "run_id": str(run_uuid),
                    "stage": failed_stage,
                    "failure_reason": failure_reason,
                },
            )
        return "failed"

    finally:
        if (
            resolved_sandbox_client is not None
            and ctx is not None
            and ctx.active_sandbox_run_id is not None
        ):
            sb_run_id = ctx.active_sandbox_run_id
            try:
                destroyed = await resolved_sandbox_client.destroy_sandbox(sb_run_id)
                ctx.active_sandbox_run_id = None
                await audit.record_event(
                    run_uuid,
                    agent="coder",
                    event_type="sandbox_destroyed",
                    payload={
                        "sandbox_run_id": sb_run_id,
                        "destroyed": destroyed,
                        "cleanup": "runner_finally",
                    },
                )
            except Exception as cleanup_exc:
                _LOGGER.warning(
                    "sandbox_destroy_failed",
                    run_id=str(run_uuid),
                    sandbox_run_id=sb_run_id,
                    error_type=type(cleanup_exc).__name__,
                )
        if owns_sandbox_client and resolved_sandbox_client is not None:
            await resolved_sandbox_client.aclose()
        candidate_dir = (
            run_dir
            if run_dir is not None
            else (resolved_settings.CHECKOUT_WORKSPACE_ROOT / str(run_uuid))
        )
        if candidate_dir.exists() or candidate_dir.is_symlink():
            try:
                cleanup_fn(
                    candidate_dir,
                    workspace_root=resolved_settings.CHECKOUT_WORKSPACE_ROOT,
                )
            except Exception as exc:
                _LOGGER.warning(
                    "workspace_cleanup_failed",
                    run_id=str(run_uuid),
                    error_type=type(exc).__name__,
                )
        if lock_acquired:
            try:
                await resolved_redis.delete(lock_key)
            except Exception:
                _LOGGER.warning("run_lock_release_failed", run_id=str(run_uuid))
        if owns_github and isinstance(resolved_github, GitHubClient):
            await resolved_github.aclose()
        if owns_redis:
            await resolved_redis.aclose()
        if owns_engine and engine is not None:
            await engine.dispose()


def candidate_dir_is_link(path: Path) -> bool:
    return path.is_symlink()


def _default_enqueue_resume(run_id: str, approval_id: str) -> None:
    from worker.celery_app import celery_app

    celery_app.send_task(
        "agent_worker.resume_run",
        args=[run_id, approval_id],
        task_id=derive_resume_celery_task_id(approval_id),
        retry=False,
    )


async def sweep_approvals_async(
    *,
    settings: WorkerSettings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    enqueue_resume_fn: Callable[[str, str], None] = _default_enqueue_resume,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, int]:
    """Expire overdue pending approvals and re-enqueue unapplied decisions safely."""
    from app.models import AgentEvent

    resolved_settings = settings if settings is not None else load_worker_settings()
    owns_engine = session_factory is None
    if session_factory is None:
        engine = create_async_engine(resolved_settings.require_database_url(), pool_pre_ping=True)
        resolved_session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    else:
        engine = None
        resolved_session_factory = session_factory

    expired_count = 0
    reenqueued_count = 0
    now = now_fn() if now_fn is not None else datetime.now(UTC)
    retry_cutoff = now - timedelta(seconds=30)

    try:
        # (a) Expire pending approvals past expires_at using FOR UPDATE SKIP LOCKED.
        async with resolved_session_factory() as session:
            expired_rows = (
                (
                    await session.execute(
                        select(Approval)
                        .where(
                            Approval.decision.is_(None),
                            Approval.status == "pending",
                            Approval.expires_at.is_not(None),
                            Approval.expires_at <= now,
                        )
                        .with_for_update(of=Approval, skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for approval in expired_rows:
                approval.status = "expired"
                approval.applied_at = now
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == approval.run_id))
                ).scalar_one_or_none()
                if run is not None:
                    task = (
                        await session.execute(select(Task).where(Task.id == run.task_id))
                    ).scalar_one_or_none()
                    if approval.approval_type == "final_review":
                        if task is not None and task.status == TaskStatus.AWAITING_HUMAN_REVIEW:
                            task.status = TaskStatus.CANCELLED
                            task.failure_reason = "FINAL_REVIEW_EXPIRED"
                            task.current_stage = "await_final_review"
                        if run.status == TaskStatus.AWAITING_HUMAN_REVIEW:
                            run.status = TaskStatus.CANCELLED
                            if run.completed_at is None:
                                run.completed_at = now
                    else:
                        if task is not None and task.status == TaskStatus.AWAITING_PLAN_APPROVAL:
                            task.status = TaskStatus.CANCELLED
                            task.failure_reason = "APPROVAL_EXPIRED"
                            task.current_stage = "await_plan_approval"
                        if run.status == TaskStatus.AWAITING_PLAN_APPROVAL:
                            run.status = TaskStatus.CANCELLED
                            if run.completed_at is None:
                                run.completed_at = now
                session.add(
                    AgentEvent(
                        run_id=approval.run_id,
                        agent="sweeper",
                        event_type="approval_expired",
                        payload={
                            "approval_id": str(approval.id),
                            "approval_type": approval.approval_type,
                            "plan_artifact_id": (
                                str(approval.plan_artifact_id)
                                if approval.plan_artifact_id
                                else None
                            ),
                            "plan_version": approval.plan_version,
                            "plan_hash": approval.plan_hash,
                            "diff_hash": approval.diff_hash,
                            "verification_result_hash": approval.verification_result_hash,
                            "base_sha": approval.base_sha,
                            "expires_at": (
                                approval.expires_at.isoformat() if approval.expires_at else None
                            ),
                        },
                    )
                )
                expired_count += 1
            await session.commit()

        if expired_count > 0:
            try:
                sweeper_redis: Redis = Redis.from_url(
                    resolved_settings.resolved_broker_url(),
                    socket_connect_timeout=2.0,
                    socket_timeout=2.0,
                )
                try:
                    async with resolved_session_factory() as wake_session:
                        for approval in expired_rows:
                            run_obj = (
                                await wake_session.execute(
                                    select(TaskRun.task_id, Task.created_by)
                                    .join(Task, TaskRun.task_id == Task.id)
                                    .where(TaskRun.id == approval.run_id)
                                )
                            ).first()
                            if run_obj is not None:
                                msg = json.dumps(
                                    {"task_id": str(run_obj[0]), "type": "approval_expired"},
                                    separators=(",", ":"),
                                )
                                await sweeper_redis.publish(f"stream:task:{run_obj[0]}", msg)
                                await sweeper_redis.publish(f"stream:user:{run_obj[1]}", msg)
                finally:
                    await sweeper_redis.aclose()
            except Exception:
                pass

        # (b) Re-enqueue decided approvals that still have applied_at IS NULL after 30s.
        to_enqueue: list[tuple[str, str]] = []
        async with resolved_session_factory() as session:
            unapplied_rows = (
                (
                    await session.execute(
                        select(Approval)
                        .where(
                            Approval.decision.is_not(None),
                            Approval.applied_at.is_(None),
                            Approval.decided_at.is_not(None),
                            Approval.decided_at <= retry_cutoff,
                        )
                        .with_for_update(of=Approval, skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for approval in unapplied_rows:
                to_enqueue.append((str(approval.run_id), str(approval.id)))

        for run_id_str, approval_id_str in to_enqueue:
            try:
                enqueue_resume_fn(run_id_str, approval_id_str)
                reenqueued_count += 1
            except Exception as exc:
                _LOGGER.warning(
                    "sweep_reenqueue_failed",
                    run_id=run_id_str,
                    approval_id=approval_id_str,
                    error_type=type(exc).__name__,
                )

        return {"expired": expired_count, "reenqueued": reenqueued_count}
    finally:
        if owns_engine and engine is not None:
            await engine.dispose()
