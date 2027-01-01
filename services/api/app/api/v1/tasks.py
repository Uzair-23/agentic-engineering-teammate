from __future__ import annotations

import base64
import hashlib
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, NoReturn, cast
from uuid import UUID

import structlog
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from github_client import (
    GitHubClient,
    GitHubClientError,
    GitHubIssue,
    GitHubIssueComment,
    GitHubRepository,
    IssueIsPullRequest,
    NotFound,
    PermissionDenied,
    RateLimited,
    Unauthorized,
)
from pydantic import ValidationError
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    InvestigationReport,
    PlanArtifactMetadata,
    PRCompareSummary,
    PRContentInputs,
    PRTestRunClaim,
    StaticCheckReport,
    TestRunResult,
    VerificationResult,
    build_pr_body,
    build_pr_title,
    compute_canonical_hash,
)
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import (
    AppSettings,
    CurrentUser,
    DbSession,
    OptionalGitHubAppClient,
    RedisClient,
    TaskEnqueuerDep,
    ensure_eval_repo_allowed,
    is_eval_service_actor,
)
from app.core.config import Settings
from app.core.rate_limit import enforce_rate_limit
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
    ToolExecution,
    User,
)
from app.schemas import (
    EventRead,
    FinalReviewDecisionRequest,
    FinalReviewDecisionResponse,
    FinalReviewRead,
    PaginatedResponse,
    PlanApprovalSummary,
    PlanDecisionRequest,
    PlanDecisionResponse,
    PlanVersionRead,
    PRPreviewRead,
    PullRequestRead,
    PullRequestRetryResponse,
    ReportPlanSummary,
    ReportTotals,
    RepositoryRead,
    StoredFinalReviewDecision,
    StoredPlanDecision,
    TaskCodingSummary,
    TaskCreate,
    TaskDiffRead,
    TaskFinalReportRead,
    TaskPlanRead,
    TaskRead,
    TaskRunSummary,
    TaskVerificationRead,
    TaskVerificationSummary,
    ToolExecutionRead,
)
from app.services.audit import record_audit_log
from app.services.event_stream import publish_stream_wakeup
from app.services.issue_snapshot import build_issue_snapshot
from app.services.task_queue import CANCEL_FLAG_TTL_SECONDS, cancel_flag_key

router = APIRouter(prefix="/tasks", tags=["tasks"])
_LOGGER = structlog.get_logger("api.tasks")

_DEFAULT_RETRY_AFTER_SECONDS = 60


def _typed_error(
    status_code: int,
    code: str,
    message: str,
    *,
    headers: dict[str, str] | None = None,
) -> NoReturn:
    raise HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers=headers,
    )


def _retry_after_seconds(exc: RateLimited) -> int:
    if exc.retry_after_seconds is not None:
        return max(1, math.ceil(exc.retry_after_seconds))
    if exc.reset_at is not None:
        return max(1, math.ceil((exc.reset_at - datetime.now(UTC)).total_seconds()))
    return _DEFAULT_RETRY_AFTER_SECONDS


def _map_task_github_error(exc: GitHubClientError, *, context: str) -> NoReturn:
    if isinstance(exc, IssueIsPullRequest):
        _typed_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "issue_is_pull_request",
            "The specified GitHub number refers to a pull request, not an issue",
        )
    if isinstance(exc, NotFound):
        if context == "repository":
            _typed_error(
                status.HTTP_403_FORBIDDEN,
                "repository_not_connected",
                "Repository is no longer accessible on the connected GitHub installation",
            )
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "issue_not_found",
            "The specified GitHub issue was not found",
        )
    if isinstance(exc, (PermissionDenied, Unauthorized)):
        _typed_error(
            status.HTTP_403_FORBIDDEN,
            "repository_not_connected",
            "GitHub App lacks permission to access this repository",
        )
    if isinstance(exc, RateLimited):
        _typed_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "github_rate_limited",
            "GitHub API rate limit exceeded; retry later",
            headers={"Retry-After": str(_retry_after_seconds(exc))},
        )
    _typed_error(
        status.HTTP_502_BAD_GATEWAY,
        "github_upstream_error",
        "GitHub upstream request failed while ingesting issue",
    )


async def _fetch_validated_issue_bundle(
    github_client: GitHubClient,
    settings: Settings,
    installation: GitHubInstallation,
    repository: Repository,
    issue_number: int,
) -> tuple[GitHubRepository, GitHubIssue, list[GitHubIssueComment], str | None]:
    try:
        remote_repo = await github_client.get_repository(
            installation.installation_id,
            repository.owner,
            repository.name,
        )
    except GitHubClientError as exc:
        _map_task_github_error(exc, context="repository")

    raw_lang = remote_repo.language
    normalized_lang = (
        raw_lang.strip().lower() if isinstance(raw_lang, str) and raw_lang.strip() else None
    )
    if normalized_lang is not None and normalized_lang not in settings.SUPPORTED_LANGUAGES:
        _typed_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "repository_unsupported",
            f"Repository primary language {raw_lang!r} is outside supported languages",
        )

    try:
        issue = await github_client.get_issue(
            installation.installation_id,
            repository.owner,
            repository.name,
            issue_number,
        )
    except GitHubClientError as exc:
        _map_task_github_error(exc, context="issue")

    if issue.state != "open":
        _typed_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "issue_closed",
            f"GitHub issue #{issue_number} is closed; only open issues are accepted",
        )

    try:
        comments = await github_client.list_issue_comments(
            installation.installation_id,
            repository.owner,
            repository.name,
            issue_number,
            max_comments=settings.ISSUE_MAX_COMMENTS,
        )
    except GitHubClientError as exc:
        _map_task_github_error(exc, context="issue")

    return remote_repo, issue, comments, normalized_lang


async def _get_owned_task(
    session: DbSession,
    task_id: UUID,
    user_id: UUID,
) -> Task:
    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.created_by == user_id),
        )
    ).scalar_one_or_none()
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found",
        )
    return task


@router.post("", response_model=TaskRead, status_code=status.HTTP_201_CREATED)
async def create_task(
    request: Request,
    payload: TaskCreate,
    current_user: CurrentUser,
    session: DbSession,
    response: Response,
    settings: AppSettings,
    github_client: OptionalGitHubAppClient,
    task_enqueuer: TaskEnqueuerDep,
    redis: RedisClient,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> TaskRead:
    """Create a durable task, run, snapshot artifact, and events idempotently."""
    await enforce_rate_limit(
        redis,
        bucket="task_create:user",
        subject=str(current_user.id),
        limit=settings.RATE_LIMIT_TASK_CREATE_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )
    if idempotency_key is None or not idempotency_key.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header is required",
        )
    normalized_key = idempotency_key.strip()
    if len(normalized_key) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key header must be 255 characters or fewer",
        )

    existing = (
        await session.execute(
            select(Task).where(
                Task.created_by == current_user.id,
                Task.idempotency_key == normalized_key,
            ),
        )
    ).scalar_one_or_none()
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return TaskRead.model_validate(existing)

    if not settings.NEW_TASKS_ENABLED:
        _typed_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "new_tasks_disabled",
            "New task creation is temporarily paused for maintenance.",
        )

    repo_row = (
        await session.execute(
            select(Repository, GitHubInstallation)
            .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
            .where(
                Repository.id == payload.repository_id,
                GitHubInstallation.user_id == current_user.id,
            ),
        )
    ).first()
    if repo_row is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "repository_not_found",
            "Repository not found",
        )
    repository, installation = repo_row[0], repo_row[1]
    ensure_eval_repo_allowed(request, settings, repository)

    if (
        not repository.is_active
        or installation.deleted_at is not None
        or installation.suspended_at is not None
    ):
        _typed_error(
            status.HTTP_403_FORBIDDEN,
            "repository_not_connected",
            "Repository is not actively connected to a GitHub installation",
        )

    issue_title: str | None = None
    issue_url: str | None = None
    snapshot_payload: dict[str, object] | None = None
    unknown_language_warning = False

    if github_client is not None:
        (
            remote_repo,
            issue,
            comments,
            normalized_lang,
        ) = await _fetch_validated_issue_bundle(
            github_client,
            settings,
            installation,
            repository,
            payload.issue_number,
        )
        repository.language = remote_repo.language
        issue_title = issue.title[:512]
        issue_url = str(issue.html_url)[:1024]
        unknown_language_warning = normalized_lang is None
        snapshot_payload = build_issue_snapshot(
            issue,
            comments,
            max_comments=settings.ISSUE_MAX_COMMENTS,
            max_body_chars=settings.ISSUE_MAX_BODY_CHARS,
        )

    task = Task(
        repository_id=repository.id,
        issue_number=payload.issue_number,
        issue_title=issue_title,
        issue_url=issue_url,
        status=TaskStatus.CREATED,
        current_stage="created",
        failure_reason=None,
        created_by=current_user.id,
        idempotency_key=normalized_key,
    )

    try:
        async with session.begin_nested():
            bind = getattr(session, "bind", None)
            if bind is not None and bind.dialect.name == "postgresql":
                for lock_scope in (f"user:{current_user.id}", f"repo:{repository.id}"):
                    lock_key = int.from_bytes(
                        hashlib.sha256(lock_scope.encode("utf-8")).digest()[:8],
                        "big",
                        signed=True,
                    )
                    await session.execute(
                        text("SELECT pg_advisory_xact_lock(:key)"),
                        {"key": lock_key},
                    )

            active_statuses = (
                TaskStatus.CREATED,
                TaskStatus.QUEUED,
                TaskStatus.ANALYZING,
                TaskStatus.AWAITING_PLAN_APPROVAL,
                TaskStatus.PLANNING_APPROVED,
                TaskStatus.CODING,
                TaskStatus.TESTING,
                TaskStatus.REVIEWING,
                TaskStatus.AWAITING_HUMAN_REVIEW,
                TaskStatus.CREATING_PR,
            )
            user_active_count = int(
                (
                    await session.execute(
                        select(func.count(Task.id)).where(
                            Task.created_by == current_user.id,
                            Task.status.in_(active_statuses),
                        )
                    )
                ).scalar_one_or_none()
                or 0
            )
            if user_active_count >= settings.MAX_ACTIVE_TASKS_PER_USER:
                _typed_error(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "user_concurrency_limit_exceeded",
                    f"Active task limit reached ({settings.MAX_ACTIVE_TASKS_PER_USER} "
                    "concurrent tasks per user).",
                )

            repo_active_count = int(
                (
                    await session.execute(
                        select(func.count(Task.id)).where(
                            Task.repository_id == repository.id,
                            Task.status.in_(active_statuses),
                        )
                    )
                ).scalar_one_or_none()
                or 0
            )
            if repo_active_count >= settings.MAX_ACTIVE_TASKS_PER_REPOSITORY:
                _typed_error(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "repo_concurrency_limit_exceeded",
                    f"Active task limit reached for this repository "
                    f"({settings.MAX_ACTIVE_TASKS_PER_REPOSITORY} concurrent task per repository).",
                )

            if settings.USER_DAILY_TOKEN_LIMIT is not None:
                cutoff = datetime.now(UTC) - timedelta(hours=24)
                llm_events = (
                    (
                        await session.execute(
                            select(AgentEvent)
                            .join(TaskRun, AgentEvent.run_id == TaskRun.id)
                            .join(Task, TaskRun.task_id == Task.id)
                            .where(
                                Task.created_by == current_user.id,
                                AgentEvent.event_type == "llm_call",
                                AgentEvent.created_at >= cutoff,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                tokens_24h = sum(
                    _coerce_int(
                        (ev.payload if isinstance(ev.payload, dict) else {}).get("total_tokens")
                    )
                    for ev in llm_events
                )
                if tokens_24h >= settings.USER_DAILY_TOKEN_LIMIT:
                    _typed_error(
                        status.HTTP_429_TOO_MANY_REQUESTS,
                        "user_daily_token_limit_exceeded",
                        f"Daily token quota exceeded ({tokens_24h}/"
                        f"{settings.USER_DAILY_TOKEN_LIMIT} tokens used in the last 24h).",
                    )

            session.add(task)
            await session.flush()

            run = TaskRun(task_id=task.id, status=TaskStatus.CREATED)
            session.add(run)
            await session.flush()

            session.add(
                AgentEvent(
                    run_id=run.id,
                    agent="api",
                    event_type="task_created",
                    payload={
                        "task_id": str(task.id),
                        "repository_id": str(repository.id),
                        "issue_number": payload.issue_number,
                    },
                )
            )

            if snapshot_payload is not None:
                artifact = Artifact(
                    run_id=run.id,
                    artifact_type="issue_snapshot",
                    storage_key=f"db://task-runs/{run.id}/issue_snapshot.json",
                    artifact_metadata=snapshot_payload,
                )
                session.add(artifact)
                await session.flush()

                comments_list = snapshot_payload.get("comments")
                comments_count = len(comments_list) if isinstance(comments_list, list) else 0
                session.add(
                    AgentEvent(
                        run_id=run.id,
                        agent="api",
                        event_type="issue_ingested",
                        payload={
                            "task_id": str(task.id),
                            "repository_id": str(repository.id),
                            "issue_number": payload.issue_number,
                            "artifact_id": str(artifact.id),
                            "content_hash": snapshot_payload.get("content_hash"),
                            "comments_ingested": comments_count,
                            "untrusted": True,
                        },
                    )
                )

            if unknown_language_warning:
                session.add(
                    AgentEvent(
                        run_id=run.id,
                        agent="api",
                        event_type="repository_language_unknown",
                        payload={
                            "level": "warning",
                            "repository_id": str(repository.id),
                            "message": (
                                "GitHub reported no primary language for this repository; "
                                "allowing task creation under configured policy"
                            ),
                        },
                    )
                )

            await session.flush()
            await record_audit_log(
                session,
                actor_user_id=current_user.id,
                actor_type="eval_service" if is_eval_service_actor(request) else "user",
                action="task_create",
                target_type="task",
                target_id=str(task.id),
                result="success",
                metadata={
                    "repository_id": str(repository.id),
                    "issue_number": payload.issue_number,
                },
            )
    except IntegrityError:
        await session.rollback()
        raced_existing = (
            await session.execute(
                select(Task).where(
                    Task.created_by == current_user.id,
                    Task.idempotency_key == normalized_key,
                ),
            )
        ).scalar_one()
        response.status_code = status.HTTP_200_OK
        return TaskRead.model_validate(raced_existing)

    await session.commit()
    await session.refresh(task)
    await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)

    try:
        celery_task_id = await task_enqueuer.enqueue_investigation(task.id, run.id)
    except Exception as exc:
        _LOGGER.error(
            "task_enqueue_failed",
            task_id=str(task.id),
            run_id=str(run.id),
            error_type=type(exc).__name__,
            error=str(exc),
        )
    else:
        task.status = TaskStatus.QUEUED
        task.current_stage = "queued"
        run.status = TaskStatus.QUEUED
        session.add(
            AgentEvent(
                run_id=run.id,
                agent="api",
                event_type="task_queued",
                payload={
                    "task_id": str(task.id),
                    "run_id": str(run.id),
                    "celery_task_id": celery_task_id,
                },
            )
        )
        await session.commit()
        await session.refresh(task)
        await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)

    response.status_code = status.HTTP_201_CREATED
    return TaskRead.model_validate(task)


@router.post("/{task_id}/cancel", response_model=TaskRead)
async def cancel_task(
    request: Request,
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    redis: RedisClient,
) -> TaskRead:
    """Signal cancellation for a task via Redis flag and durable DB status."""
    task = await _get_owned_task(session, task_id, current_user.id)
    if task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
        _typed_error(
            status.HTTP_409_CONFLICT,
            "task_already_terminal",
            f"Cannot cancel task in terminal status {task.status.value}",
        )

    try:
        await redis.set(cancel_flag_key(task.id), "1", ex=CANCEL_FLAG_TTL_SECONDS)
    except Exception as exc:
        _LOGGER.warning(
            "task_cancel_flag_set_failed",
            task_id=str(task.id),
            error_type=type(exc).__name__,
        )

    if task.status == TaskStatus.CANCELLED:
        return TaskRead.model_validate(task)

    task.status = TaskStatus.CANCELLED
    task.failure_reason = "cancelled_by_user"
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="eval_service" if is_eval_service_actor(request) else "user",
        action="task_cancel",
        target_type="task",
        target_id=str(task.id),
        result="success",
    )

    latest_run = (
        await session.execute(
            select(TaskRun)
            .where(TaskRun.task_id == task.id)
            .order_by(TaskRun.created_at.desc(), TaskRun.id.desc())
            .limit(1),
        )
    ).scalar_one_or_none()
    if latest_run is not None:
        if latest_run.status not in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }:
            latest_run.status = TaskStatus.CANCELLED
            latest_run.completed_at = datetime.now(UTC)
        session.add(
            AgentEvent(
                run_id=latest_run.id,
                agent="api",
                event_type="cancellation_requested",
                payload={
                    "task_id": str(task.id),
                    "stage": task.current_stage,
                },
            )
        )

    await session.commit()
    await session.refresh(task)
    await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)
    return TaskRead.model_validate(task)


def _coerce_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


_SANDBOX_TOOL_NAMES = (
    "list_workspace_files",
    "read_workspace_file",
    "search_workspace",
    "apply_patch",
    "get_git_diff",
    "run_allowed_command",
)
_EXECUTION_LOG_MAX_CHARS = 2048


def _truncate_log_text(
    value: object, max_chars: int = _EXECUTION_LOG_MAX_CHARS
) -> tuple[str, bool]:
    if not isinstance(value, str):
        return "", False
    if len(value) <= max_chars:
        return value, False
    return value[:max_chars], True


async def _load_run_summaries(
    session: DbSession,
    task_ids: list[UUID],
) -> tuple[
    dict[UUID, TaskRunSummary],
    dict[UUID, TaskCodingSummary | None],
    dict[UUID, TaskVerificationSummary | None],
]:
    if not task_ids:
        return {}, {}, {}

    run_rows = (
        await session.execute(
            select(TaskRun.id, TaskRun.task_id)
            .where(TaskRun.task_id.in_(task_ids))
            .order_by(TaskRun.task_id, TaskRun.created_at.desc(), TaskRun.id.desc())
        )
    ).all()

    latest_run_by_task: dict[UUID, UUID] = {}
    for run_id, run_task_id in run_rows:
        if run_task_id not in latest_run_by_task:
            latest_run_by_task[run_task_id] = run_id

    if not latest_run_by_task:
        return {}, {}, {}

    run_ids = list(latest_run_by_task.values())
    run_to_task = {run_id: task_id for task_id, run_id in latest_run_by_task.items()}
    llm_counts: dict[UUID, int] = {task_id: 0 for task_id in latest_run_by_task}
    token_totals: dict[UUID, int] = {task_id: 0 for task_id in latest_run_by_task}
    latest_models: dict[UUID, str | None] = {task_id: None for task_id in latest_run_by_task}

    event_rows = (
        await session.execute(
            select(AgentEvent.run_id, AgentEvent.payload)
            .where(
                AgentEvent.run_id.in_(run_ids),
                AgentEvent.event_type == "llm_call",
            )
            .order_by(AgentEvent.created_at.asc(), AgentEvent.id.asc())
        )
    ).all()

    for event_run_id, payload in event_rows:
        if not isinstance(event_run_id, UUID):
            continue
        target_task_id = run_to_task.get(event_run_id)
        if target_task_id is None:
            continue
        llm_counts[target_task_id] += 1
        if isinstance(payload, dict):
            total_tokens = payload.get("total_tokens")
            if total_tokens is not None:
                token_totals[target_task_id] += _coerce_int(total_tokens)
            else:
                token_totals[target_task_id] += _coerce_int(
                    payload.get("input_tokens")
                ) + _coerce_int(payload.get("output_tokens"))
            model_name = payload.get("model")
            if isinstance(model_name, str) and model_name:
                latest_models[target_task_id] = model_name

    latest_diff_meta: dict[UUID, dict[str, Any]] = {}
    latest_checks_meta: dict[UUID, dict[str, Any]] = {}
    latest_verification_meta: dict[UUID, dict[str, Any]] = {}
    artifact_rows = (
        await session.execute(
            select(Artifact.run_id, Artifact.artifact_type, Artifact.artifact_metadata)
            .where(
                Artifact.run_id.in_(run_ids),
                Artifact.artifact_type.in_(
                    ["code_diff", "static_check_report", "verification_result"]
                ),
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
    ).all()
    for row in artifact_rows:
        if not isinstance(row, tuple) or len(row) != 3:
            continue
        art_run_id, art_type, art_meta = row
        if not isinstance(art_run_id, UUID) or not isinstance(art_meta, dict):
            continue
        target_task_id = run_to_task.get(art_run_id)
        if target_task_id is None:
            continue
        if art_type == "code_diff" and target_task_id not in latest_diff_meta:
            latest_diff_meta[target_task_id] = art_meta
        elif art_type == "static_check_report" and target_task_id not in latest_checks_meta:
            latest_checks_meta[target_task_id] = art_meta
        elif art_type == "verification_result" and target_task_id not in latest_verification_meta:
            latest_verification_meta[target_task_id] = art_meta

    sandbox_timestamps: dict[UUID, list[datetime]] = {}
    lifecycle_rows = (
        await session.execute(
            select(AgentEvent.run_id, AgentEvent.created_at)
            .where(
                AgentEvent.run_id.in_(run_ids),
                AgentEvent.event_type.in_(["sandbox_created", "sandbox_destroyed"]),
            )
            .order_by(AgentEvent.created_at.asc(), AgentEvent.id.asc())
        )
    ).all()
    for row in lifecycle_rows:
        if not isinstance(row, tuple) or len(row) != 2:
            continue
        ev_run_id, ev_ts = row
        if not isinstance(ev_run_id, UUID) or not isinstance(ev_ts, datetime):
            continue
        target_task_id = run_to_task.get(ev_run_id)
        if target_task_id is not None:
            sandbox_timestamps.setdefault(target_task_id, []).append(ev_ts)

    sandbox_tool_durations: dict[UUID, int] = {}
    has_sandbox_tools: set[UUID] = set()
    tool_rows = (
        await session.execute(
            select(ToolExecution.run_id, ToolExecution.duration_ms).where(
                ToolExecution.run_id.in_(run_ids),
                ToolExecution.tool_name.in_(_SANDBOX_TOOL_NAMES),
            )
        )
    ).all()
    for row in tool_rows:
        if not isinstance(row, tuple) or len(row) != 2:
            continue
        tool_run_id, duration_val = row
        if not isinstance(tool_run_id, UUID):
            continue
        target_task_id = run_to_task.get(tool_run_id)
        if target_task_id is None:
            continue
        has_sandbox_tools.add(target_task_id)
        if isinstance(duration_val, int) and duration_val >= 0:
            sandbox_tool_durations[target_task_id] = (
                sandbox_tool_durations.get(target_task_id, 0) + duration_val
            )

    run_summaries = {
        task_id: TaskRunSummary(
            llm_calls=llm_counts[task_id],
            tokens=token_totals[task_id],
            model=latest_models[task_id],
        )
        for task_id in latest_run_by_task
    }

    coding_summaries: dict[UUID, TaskCodingSummary | None] = {}
    for task_id in latest_run_by_task:
        diff_meta = latest_diff_meta.get(task_id)
        checks_meta = latest_checks_meta.get(task_id)
        ts_list = sandbox_timestamps.get(task_id, [])
        tool_present = task_id in has_sandbox_tools

        if diff_meta is None and checks_meta is None and not ts_list and not tool_present:
            coding_summaries[task_id] = None
            continue

        sandbox_duration_ms: int | None = None
        if len(ts_list) >= 2:
            sandbox_duration_ms = max(
                0, int(round((max(ts_list) - min(ts_list)).total_seconds() * 1000))
            )
        elif tool_present:
            sandbox_duration_ms = sandbox_tool_durations.get(task_id, 0)

        passed_raw = checks_meta.get("passed") if checks_meta is not None else None
        static_passed = passed_raw if isinstance(passed_raw, bool) else None

        coding_summaries[task_id] = TaskCodingSummary(
            files_changed=_coerce_int(diff_meta.get("files_changed")) if diff_meta else 0,
            lines_added=_coerce_int(diff_meta.get("insertions")) if diff_meta else 0,
            lines_removed=_coerce_int(diff_meta.get("deletions")) if diff_meta else 0,
            static_checks_passed=static_passed,
            sandbox_duration_ms=sandbox_duration_ms,
        )

    verification_summaries: dict[UUID, TaskVerificationSummary | None] = {}
    for task_id in latest_run_by_task:
        ver_meta = latest_verification_meta.get(task_id)
        if ver_meta is None:
            verification_summaries[task_id] = None
            continue
        raw_outcome = ver_meta.get("outcome")
        outcome = raw_outcome if raw_outcome in {"ready_for_review", "needs_human_review"} else None
        raw_reasons = ver_meta.get("reasons")
        reasons = (
            [str(r) for r in raw_reasons if isinstance(r, str)]
            if isinstance(raw_reasons, list)
            else []
        )
        raw_attempts = ver_meta.get("repair_attempts")
        attempts_used = len(raw_attempts) if isinstance(raw_attempts, list) else 0
        tests_passed = 0
        tests_failed = 0
        raw_runs = ver_meta.get("test_runs")
        if isinstance(raw_runs, list):
            for tr in raw_runs:
                if isinstance(tr, dict):
                    counts = tr.get("counts")
                    if isinstance(counts, dict):
                        tests_passed += _coerce_int(counts.get("passed"))
                        tests_failed += _coerce_int(counts.get("failed")) + _coerce_int(
                            counts.get("errors")
                        )
        verification_summaries[task_id] = TaskVerificationSummary(
            outcome=cast(Any, outcome),
            reasons=reasons,
            repair_attempts_used=attempts_used,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            total_tokens=token_totals.get(task_id, 0),
        )

    return run_summaries, coding_summaries, verification_summaries


TaskStatusGroup = Literal["waiting_for_me", "running", "finished", "failed"]


def _encode_task_cursor(created_at: datetime, task_id: UUID) -> str:
    raw = f"{created_at.isoformat()}|{task_id}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_task_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_str, id_str = raw.split("|", 1)
        return datetime.fromisoformat(ts_str), UUID(id_str)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid pagination cursor",
        ) from exc


@router.get("", response_model=PaginatedResponse[TaskRead])
async def list_tasks(
    current_user: CurrentUser,
    session: DbSession,
    status_group: TaskStatusGroup | None = None,
    repository_id: UUID | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[TaskRead]:
    """List tasks created by the current user with optional filters and cursor pagination."""
    filters: list[Any] = [Task.created_by == current_user.id]
    if repository_id is not None:
        filters.append(Task.repository_id == repository_id)
    if q is not None and q.strip():
        filters.append(Task.issue_title.ilike(f"%{q.strip()}%"))

    if status_group == "waiting_for_me":
        filters.append(
            or_(
                Task.status.in_(
                    (TaskStatus.AWAITING_PLAN_APPROVAL, TaskStatus.AWAITING_HUMAN_REVIEW)
                ),
                and_(
                    Task.status == TaskStatus.CREATING_PR,
                    Task.current_stage == "pr_retry_available",
                ),
            )
        )
    elif status_group == "running":
        filters.append(
            or_(
                Task.status.in_(
                    (
                        TaskStatus.CREATED,
                        TaskStatus.QUEUED,
                        TaskStatus.ANALYZING,
                        TaskStatus.PLANNING_APPROVED,
                        TaskStatus.CODING,
                        TaskStatus.TESTING,
                        TaskStatus.REVIEWING,
                    )
                ),
                and_(
                    Task.status == TaskStatus.CREATING_PR,
                    or_(
                        Task.current_stage.is_(None),
                        Task.current_stage != "pr_retry_available",
                    ),
                ),
            )
        )
    elif status_group == "finished":
        filters.append(Task.status.in_((TaskStatus.COMPLETED, TaskStatus.CANCELLED)))
    elif status_group == "failed":
        filters.append(Task.status == TaskStatus.FAILED)

    total = int(
        (await session.execute(select(func.count()).select_from(Task).where(*filters))).scalar_one()
    )

    page_filters = list(filters)
    if cursor is not None:
        cursor_ts, cursor_id = _decode_task_cursor(cursor)
        page_filters.append(
            or_(
                Task.created_at < cursor_ts,
                and_(Task.created_at == cursor_ts, Task.id < cursor_id),
            )
        )

    stmt = (
        select(Task)
        .where(*page_filters)
        .order_by(Task.created_at.desc(), Task.id.desc())
        .limit(limit + 1 if cursor is not None else limit)
        .offset(0 if cursor is not None else offset)
    )
    fetched = list((await session.execute(stmt)).scalars().all())
    has_more = cursor is not None and len(fetched) > limit
    rows = fetched[:limit]
    next_cursor = (
        _encode_task_cursor(rows[-1].created_at, rows[-1].id)
        if rows and (has_more or (cursor is None and offset + len(rows) < total))
        else None
    )

    summaries, coding_summaries, verification_summaries = await _load_run_summaries(
        session, [row.id for row in rows]
    )
    return PaginatedResponse[TaskRead](
        items=[
            TaskRead.model_validate(row).model_copy(
                update={
                    "run_summary": summaries.get(row.id, TaskRunSummary()),
                    "coding_summary": coding_summaries.get(row.id),
                    "verification_summary": verification_summaries.get(row.id),
                }
            )
            for row in rows
        ],
        total=total,
        limit=limit,
        offset=0 if cursor is not None else offset,
        next_cursor=next_cursor,
    )


@router.get("/{task_id}", response_model=TaskRead)
async def get_task(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> TaskRead:
    """Return a single task owned by the current user."""
    task = await _get_owned_task(session, task_id, current_user.id)
    summaries, coding_summaries, verification_summaries = await _load_run_summaries(
        session, [task.id]
    )
    return TaskRead.model_validate(task).model_copy(
        update={
            "run_summary": summaries.get(task.id, TaskRunSummary()),
            "coding_summary": coding_summaries.get(task.id),
            "verification_summary": verification_summaries.get(task.id),
        }
    )


@router.get("/{task_id}/investigation", response_model=InvestigationReport)
async def get_task_investigation(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> InvestigationReport:
    """Return the latest investigation_report artifact for a task owned by the current user."""
    await _get_owned_task(session, task_id, current_user.id)

    artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "investigation_report",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "investigation_not_found",
            "Investigation report not found",
        )

    try:
        return InvestigationReport.model_validate(artifact.artifact_metadata)
    except ValidationError as exc:
        _LOGGER.error(
            "invalid_investigation_report_artifact",
            task_id=str(task_id),
            artifact_id=str(artifact.id),
            error=str(exc),
        )
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_investigation_report",
            "Stored investigation report failed schema validation",
        )


@router.get("/{task_id}/events", response_model=PaginatedResponse[EventRead])
async def list_task_events(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    after_seq: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[EventRead]:
    """Return chronological agent events for a task owned by the current user."""
    await _get_owned_task(session, task_id, current_user.id)

    filters = [AgentEvent.task_id == task_id]
    if after_seq is not None:
        filters.append(AgentEvent.seq > after_seq)

    total_stmt = select(func.count()).select_from(AgentEvent).where(*filters)
    total = int((await session.execute(total_stmt)).scalar_one())

    events_stmt = (
        select(AgentEvent)
        .where(*filters)
        .order_by(AgentEvent.seq.asc())
        .limit(limit)
        .offset(0 if after_seq is not None else offset)
    )
    rows = (await session.execute(events_stmt)).scalars().all()
    return PaginatedResponse[EventRead](
        items=[EventRead.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=0 if after_seq is not None else offset,
    )


@router.get("/{task_id}/diff", response_model=TaskDiffRead)
async def get_task_diff(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> TaskDiffRead:
    """Return the latest code_diff artifact (with stats, hash, and static checks) for a task."""
    await _get_owned_task(session, task_id, current_user.id)

    diff_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "code_diff",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if diff_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "diff_not_found",
            "Code diff artifact not found",
        )

    try:
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_artifact.artifact_metadata)
    except ValidationError as exc:
        _LOGGER.error(
            "invalid_code_diff_artifact",
            task_id=str(task_id),
            artifact_id=str(diff_artifact.id),
            error=str(exc),
        )
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_code_diff",
            "Stored code diff artifact failed schema validation",
        )

    checks_artifact = (
        await session.execute(
            select(Artifact)
            .where(
                Artifact.run_id == diff_artifact.run_id,
                Artifact.artifact_type == "static_check_report",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    checks_report: StaticCheckReport | None = None
    if checks_artifact is not None:
        try:
            checks_report = StaticCheckReport.model_validate(checks_artifact.artifact_metadata)
        except ValidationError as exc:
            _LOGGER.warning(
                "invalid_static_check_report_artifact",
                task_id=str(task_id),
                artifact_id=str(checks_artifact.id),
                error=str(exc),
            )

    return TaskDiffRead(
        artifact_id=diff_artifact.id,
        run_id=diff_artifact.run_id,
        created_at=diff_artifact.created_at,
        base_sha=diff_meta.base_sha,
        branch_name=diff_meta.branch_name,
        files_changed=diff_meta.files_changed,
        lines_added=diff_meta.insertions,
        lines_removed=diff_meta.deletions,
        files=diff_meta.files,
        diff_text=diff_meta.diff_text,
        truncated=diff_meta.truncated,
        content_hash=diff_meta.content_hash,
        static_check_report=checks_report,
    )


@router.get("/{task_id}/executions", response_model=PaginatedResponse[ToolExecutionRead])
async def list_task_executions(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PaginatedResponse[ToolExecutionRead]:
    """Return chronological ToolExecution audit rows with truncated outputs for a task."""
    await _get_owned_task(session, task_id, current_user.id)

    total = int(
        (
            await session.execute(
                select(func.count())
                .select_from(ToolExecution)
                .join(TaskRun, ToolExecution.run_id == TaskRun.id)
                .where(TaskRun.task_id == task_id)
            )
        ).scalar_one()
    )

    rows = (
        (
            await session.execute(
                select(ToolExecution)
                .join(TaskRun, ToolExecution.run_id == TaskRun.id)
                .where(TaskRun.task_id == task_id)
                .order_by(ToolExecution.created_at.asc(), ToolExecution.id.asc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )

    items: list[ToolExecutionRead] = []
    for row in rows:
        summary = row.input_summary if isinstance(row.input_summary, dict) else {}
        stdout_text, out_trunc = _truncate_log_text(summary.get("stdout"))
        stderr_text, err_trunc = _truncate_log_text(summary.get("stderr"))
        stored_trunc = bool(summary.get("output_truncated"))
        raw_paths = summary.get("target_paths")
        target_paths = (
            [str(p) for p in raw_paths if isinstance(p, str)] if isinstance(raw_paths, list) else []
        )
        exit_code_raw = summary.get("exit_code")
        exit_code = exit_code_raw if isinstance(exit_code_raw, int) else None
        raw_resource = summary.get("resource_usage")
        resource_usage = raw_resource if isinstance(raw_resource, dict) else None
        raw_operation = summary.get("operation")
        raw_command = summary.get("command")
        raw_error_code = summary.get("error_code")

        items.append(
            ToolExecutionRead(
                id=row.id,
                run_id=row.run_id,
                tool_name=row.tool_name,
                operation=raw_operation if isinstance(raw_operation, str) else None,
                command=raw_command if isinstance(raw_command, str) else None,
                target_paths=target_paths,
                status=row.status,
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
                output_truncated=bool(stored_trunc or out_trunc or err_trunc),
                duration_ms=row.duration_ms,
                resource_usage=resource_usage,
                error_code=raw_error_code if isinstance(raw_error_code, str) else None,
                created_at=row.created_at,
            )
        )

    return PaginatedResponse[ToolExecutionRead](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{task_id}/verification", response_model=TaskVerificationRead)
async def get_task_verification(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> TaskVerificationRead:
    """Return the latest verification_result artifact for a task owned by the current user."""
    await _get_owned_task(session, task_id, current_user.id)

    ver_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "verification_result",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if ver_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "verification_not_found",
            "Verification result not found",
        )

    try:
        verification = VerificationResult.model_validate(ver_artifact.artifact_metadata)
    except ValidationError as exc:
        _LOGGER.error(
            "invalid_verification_result_artifact",
            task_id=str(task_id),
            artifact_id=str(ver_artifact.id),
            error=str(exc),
        )
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_verification_result",
            "Stored verification result failed schema validation",
        )

    return TaskVerificationRead(
        artifact_id=ver_artifact.id,
        run_id=ver_artifact.run_id,
        created_at=ver_artifact.created_at,
        verification=verification,
    )


_PLAN_MAX_REVISIONS = 2
_PLAN_MAX_COMMENT_CHARS = 2000
_DECISION_API_TO_DB: dict[str, StoredPlanDecision] = {
    "approve": "approved",
    "reject": "rejected",
    "revise": "revision_requested",
}


def _to_plan_approval_summary(approval: Approval | None) -> PlanApprovalSummary | None:
    if approval is None:
        return None
    decision_val = cast(StoredPlanDecision | None, approval.decision)
    return PlanApprovalSummary(
        approval_id=approval.id,
        status=approval.status,
        decision=decision_val,
        comment=approval.comment,
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
        expires_at=approval.expires_at,
        applied_at=approval.applied_at,
    )


def _to_plan_decision_response(task_id: UUID, approval: Approval) -> PlanDecisionResponse:
    assert approval.decision is not None
    assert approval.plan_version is not None
    assert approval.plan_hash is not None
    return PlanDecisionResponse(
        approval_id=approval.id,
        task_id=task_id,
        run_id=approval.run_id,
        plan_artifact_id=approval.plan_artifact_id,
        plan_version=approval.plan_version,
        plan_hash=approval.plan_hash,
        status=approval.status,
        decision=cast(StoredPlanDecision, approval.decision),
        comment=approval.comment,
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
        expires_at=approval.expires_at,
        applied_at=approval.applied_at,
    )


@router.get("/{task_id}/plan", response_model=TaskPlanRead)
async def get_task_plan(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
) -> TaskPlanRead:
    """Return the latest implementation plan, validation warnings, and version/decision history."""
    await _get_owned_task(session, task_id, current_user.id)

    plan_artifacts = (
        (
            await session.execute(
                select(Artifact)
                .join(TaskRun, Artifact.run_id == TaskRun.id)
                .where(
                    TaskRun.task_id == task_id,
                    Artifact.artifact_type == "implementation_plan",
                )
                .order_by(Artifact.created_at.asc(), Artifact.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not plan_artifacts:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "plan_not_found",
            "No implementation plan found for this task",
        )

    approvals = (
        (
            await session.execute(
                select(Approval)
                .join(TaskRun, Approval.run_id == TaskRun.id)
                .where(
                    TaskRun.task_id == task_id,
                    Approval.approval_type == "plan_approval",
                )
                .order_by(Approval.created_at.asc(), Approval.id.asc())
            )
        )
        .scalars()
        .all()
    )

    approvals_by_artifact: dict[UUID, Approval] = {}
    approvals_by_version: dict[int, Approval] = {}
    for appr in approvals:
        if appr.plan_artifact_id is not None:
            approvals_by_artifact[appr.plan_artifact_id] = appr
        if appr.plan_version is not None:
            approvals_by_version[appr.plan_version] = appr

    history: list[PlanVersionRead] = []
    for artifact in plan_artifacts:
        try:
            meta = PlanArtifactMetadata.model_validate(artifact.artifact_metadata)
        except ValidationError as exc:
            _LOGGER.error(
                "invalid_plan_artifact",
                task_id=str(task_id),
                artifact_id=str(artifact.id),
                error=str(exc),
            )
            _typed_error(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "invalid_plan_artifact",
                "Stored implementation plan failed schema validation",
            )

        linked_approval = approvals_by_artifact.get(artifact.id) or approvals_by_version.get(
            meta.version
        )
        history.append(
            PlanVersionRead(
                artifact_id=artifact.id,
                run_id=artifact.run_id,
                version=meta.version,
                content_hash=meta.content_hash,
                created_at=artifact.created_at,
                commit_sha=meta.commit_sha,
                revision_round=meta.revision_round,
                plan=meta.plan,
                validation=meta.validation,
                warnings=list(meta.validation.warnings),
                expires_at=linked_approval.expires_at if linked_approval is not None else None,
                approval=_to_plan_approval_summary(linked_approval),
            )
        )

    return TaskPlanRead(
        task_id=task_id,
        latest=history[-1],
        history=history,
    )


@router.post("/{task_id}/plan/decision", response_model=PlanDecisionResponse)
async def decide_task_plan(
    request: Request,
    task_id: UUID,
    payload: PlanDecisionRequest,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    task_enqueuer: TaskEnqueuerDep,
    redis: RedisClient,
) -> PlanDecisionResponse:
    """Atomically record a single human plan decision and enqueue checkpoint resumption."""
    await enforce_rate_limit(
        redis,
        bucket="decision:user",
        subject=str(current_user.id),
        limit=settings.RATE_LIMIT_DECISION_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )
    task = await _get_owned_task(session, task_id, current_user.id)

    normalized_comment: str | None = None
    if payload.comment is not None:
        stripped = payload.comment.strip()
        if len(stripped) > _PLAN_MAX_COMMENT_CHARS:
            _typed_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "invalid_comment",
                f"Comment must be {_PLAN_MAX_COMMENT_CHARS} characters or fewer",
            )
        normalized_comment = stripped if stripped else None

    if payload.decision == "revise" and not normalized_comment:
        _typed_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_revision_comment",
            "A comment between 1 and 2000 characters is required when requesting revision",
        )

    latest_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "implementation_plan",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "plan_not_found",
            "No implementation plan found for this task",
        )

    try:
        latest_meta = PlanArtifactMetadata.model_validate(latest_artifact.artifact_metadata)
    except ValidationError:
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_plan_artifact",
            "Stored implementation plan failed schema validation",
        )

    if payload.plan_version != latest_meta.version or payload.plan_hash != latest_meta.content_hash:
        _typed_error(
            status.HTTP_409_CONFLICT,
            "plan_changed",
            "Submitted plan_version or plan_hash does not match the current pending plan",
        )

    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.plan_artifact_id == latest_artifact.id,
                Approval.approval_type == "plan_approval",
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        _typed_error(
            status.HTTP_409_CONFLICT,
            "approval_not_found",
            "No plan approval gate exists for the current plan",
        )

    db_decision = _DECISION_API_TO_DB[payload.decision]
    if payload.decision == "revise" and approval.decision is None:
        prior_revisions = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Approval)
                    .join(TaskRun, Approval.run_id == TaskRun.id)
                    .where(
                        TaskRun.task_id == task_id,
                        Approval.approval_type == "plan_approval",
                        Approval.decision == "revision_requested",
                    )
                )
            ).scalar_one()
        )
        if prior_revisions >= _PLAN_MAX_REVISIONS:
            _typed_error(
                status.HTTP_409_CONFLICT,
                "revision_limit",
                f"Maximum of {_PLAN_MAX_REVISIONS} plan revisions already reached",
            )

    update_stmt = (
        update(Approval)
        .where(
            Approval.id == approval.id,
            Approval.decision.is_(None),
            Approval.status == "pending",
            Approval.expires_at.is_not(None),
            Approval.expires_at > func.now(),
            Approval.plan_version == payload.plan_version,
            Approval.plan_hash == payload.plan_hash,
        )
        .values(
            decision=db_decision,
            status=db_decision,
            comment=normalized_comment,
            decided_by=current_user.id,
            decided_at=func.now(),
            updated_at=func.now(),
        )
        .returning(Approval)
    )
    updated_approval = (
        await session.execute(
            update_stmt,
            execution_options={"populate_existing": True},
        )
    ).scalar_one_or_none()

    if updated_approval is None:
        fresh = (
            await session.execute(
                select(Approval)
                .where(Approval.id == approval.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if fresh is None:
            _typed_error(
                status.HTTP_409_CONFLICT,
                "approval_not_found",
                "Plan approval record no longer exists",
            )

        if fresh.plan_version != payload.plan_version or fresh.plan_hash != payload.plan_hash:
            _typed_error(
                status.HTTP_409_CONFLICT,
                "plan_changed",
                "Plan changed before the decision could be recorded",
            )

        if fresh.decision is not None:
            is_identical_replay = (
                fresh.decision == db_decision
                and fresh.plan_version == payload.plan_version
                and fresh.plan_hash == payload.plan_hash
                and (fresh.comment or None) == normalized_comment
            )
            if is_identical_replay:
                if fresh.applied_at is None:
                    try:
                        await task_enqueuer.enqueue_resume(fresh.run_id, fresh.id)
                    except Exception as exc:
                        _LOGGER.warning(
                            "resume_replay_enqueue_failed",
                            task_id=str(task.id),
                            run_id=str(fresh.run_id),
                            approval_id=str(fresh.id),
                            error_type=type(exc).__name__,
                        )
                return _to_plan_decision_response(task.id, fresh)

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "already_decided",
                    "message": f"Plan approval was already decided as {fresh.decision!r}",
                    "existing_decision": fresh.decision,
                },
            )

        if fresh.status == "expired" or (
            fresh.expires_at is not None and fresh.expires_at <= datetime.now(UTC)
        ):
            _typed_error(
                status.HTTP_409_CONFLICT,
                "approval_expired",
                "Plan approval window has expired",
            )

        _typed_error(
            status.HTTP_409_CONFLICT,
            "plan_changed",
            "Plan approval is no longer pending",
        )

    session.add(
        AgentEvent(
            run_id=updated_approval.run_id,
            agent="api",
            event_type="plan_decision_recorded",
            payload={
                "approval_id": str(updated_approval.id),
                "decision": updated_approval.decision,
                "plan_version": updated_approval.plan_version,
                "plan_hash": updated_approval.plan_hash,
                "decided_by": str(current_user.id),
            },
        )
    )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="eval_service" if is_eval_service_actor(request) else "user",
        action="plan_decision",
        target_type="task",
        target_id=str(task.id),
        result="success",
        metadata={"decision": payload.decision, "plan_version": updated_approval.plan_version},
    )
    await session.commit()
    await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)

    try:
        await task_enqueuer.enqueue_resume(updated_approval.run_id, updated_approval.id)
    except Exception as exc:
        _LOGGER.error(
            "resume_enqueue_failed",
            task_id=str(task.id),
            run_id=str(updated_approval.run_id),
            approval_id=str(updated_approval.id),
            error_type=type(exc).__name__,
        )

    return _to_plan_decision_response(task.id, updated_approval)


def _compute_diff_artifact_hash(diff_meta: CodeDiffArtifactMetadata) -> str:
    file_stats = [
        CodeDiffFileStat(
            path=f.path,
            insertions=f.insertions,
            deletions=f.deletions,
            status=f.status,
        )
        for f in diff_meta.files
    ]
    return compute_canonical_hash(
        {
            "base_sha": diff_meta.base_sha,
            "branch_name": diff_meta.branch_name,
            "files_changed": diff_meta.files_changed,
            "insertions": diff_meta.insertions,
            "deletions": diff_meta.deletions,
            "files": [s.model_dump(mode="json") for s in file_stats],
            "diff_text": diff_meta.diff_text,
            "truncated": diff_meta.truncated,
        }
    )


def _to_final_review_response(
    task_id: UUID,
    approval: Approval,
) -> FinalReviewDecisionResponse:
    assert approval.decision is not None
    assert approval.diff_hash is not None
    assert approval.verification_result_hash is not None
    assert approval.base_sha is not None
    return FinalReviewDecisionResponse(
        approval_id=approval.id,
        task_id=task_id,
        run_id=approval.run_id,
        diff_hash=approval.diff_hash,
        verification_result_hash=approval.verification_result_hash,
        base_sha=approval.base_sha,
        status=approval.status,
        decision=cast(StoredFinalReviewDecision, approval.decision),
        comment=approval.comment,
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
        expires_at=approval.expires_at,
        applied_at=approval.applied_at,
    )


def _build_pr_test_claims(
    test_runs: list[TestRunResult],
) -> list[PRTestRunClaim]:
    return [
        PRTestRunClaim(
            phase=tr.phase,
            command=tr.command,
            exit_code=tr.exit_code,
            classification=tr.classification,
            counts=tr.counts,
            flaky=tr.flaky,
            pre_existing_failures=[
                failure.test_id for failure in tr.failures if failure.origin == "pre_existing"
            ],
            output_excerpt=tr.reason or "",
        )
        for tr in test_runs
    ]


async def _load_run_test_results(
    session: DbSession,
    run_id: UUID,
    ver_result: VerificationResult | None,
) -> list[TestRunResult]:
    rows = (
        (
            await session.execute(
                select(Artifact)
                .where(
                    Artifact.run_id == run_id,
                    Artifact.artifact_type == "test_run",
                )
                .order_by(Artifact.created_at.asc(), Artifact.id.asc())
            )
        )
        .scalars()
        .all()
    )
    results: list[TestRunResult] = []
    for row in rows:
        try:
            results.append(TestRunResult.model_validate(row.artifact_metadata))
        except ValidationError:
            continue
    if results:
        return results
    if ver_result is not None:
        for item in ver_result.test_runs:
            try:
                results.append(TestRunResult.model_validate(item))
            except ValidationError:
                continue
    return results


@router.get("/{task_id}/final-review", response_model=FinalReviewRead)
async def get_task_final_review(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    github_client: OptionalGitHubAppClient,
) -> FinalReviewRead:
    """Return final-review verdict, deterministic PR preview, warnings, and hashes."""
    task = await _get_owned_task(session, task_id, current_user.id)

    ver_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "verification_result",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if ver_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "verification_not_found",
            "Verification result not found",
        )

    diff_artifact = (
        await session.execute(
            select(Artifact)
            .where(
                Artifact.run_id == ver_artifact.run_id,
                Artifact.artifact_type == "code_diff",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if diff_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "diff_not_found",
            "Code diff artifact not found",
        )

    plan_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "implementation_plan",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if plan_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "plan_not_found",
            "Implementation plan not found",
        )

    try:
        ver_result = VerificationResult.model_validate(ver_artifact.artifact_metadata)
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_artifact.artifact_metadata)
        plan_meta = PlanArtifactMetadata.model_validate(plan_artifact.artifact_metadata)
    except ValidationError:
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_verification_artifact",
            "Stored verification, diff, or plan artifact failed schema validation",
        )

    repo = (
        await session.execute(select(Repository).where(Repository.id == task.repository_id))
    ).scalar_one()
    installation = (
        await session.execute(
            select(GitHubInstallation).where(GitHubInstallation.id == repo.installation_id)
        )
    ).scalar_one()

    pr_row = (
        await session.execute(select(PullRequest).where(PullRequest.task_id == task_id))
    ).scalar_one_or_none()
    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.run_id == ver_artifact.run_id,
                Approval.approval_type == "final_review",
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    publish_warnings: list[str] = []
    compare_summary: PRCompareSummary | None = None
    if (
        github_client is not None
        and installation.suspended_at is None
        and installation.deleted_at is None
    ):
        try:
            cmp_res = await github_client.compare_commits(
                installation.installation_id,
                repo.owner,
                repo.name,
                base=diff_meta.base_sha,
                head=repo.default_branch,
            )
            changed_ours = {f.path for f in diff_meta.files}
            overlapping = sorted(changed_ours.intersection(cmp_res.files))
            compare_summary = PRCompareSummary(
                status=cmp_res.status,
                ahead_by=cmp_res.ahead_by,
                behind_by=cmp_res.behind_by,
                overlapping_files=overlapping,
            )
            if cmp_res.status in {"ahead", "diverged"}:
                publish_warnings.append(
                    f"Base commit {diff_meta.base_sha[:7]} is {cmp_res.status} relative to "
                    f"{repo.default_branch} and may not be publishable."
                )
            elif cmp_res.behind_by > 0:
                publish_warnings.append(
                    f"Default branch {repo.default_branch} has advanced by {cmp_res.behind_by} "
                    "commit(s) since investigation."
                )
            if overlapping:
                publish_warnings.append(
                    f"Default branch also modified {len(overlapping)} overlapping file(s): "
                    + ", ".join(overlapping[:5])
                )
        except GitHubClientError:
            publish_warnings.append(
                "Could not verify default branch status from GitHub for live publish warnings."
            )

    if ver_result.review_report is not None and ver_result.review_report.review_incomplete:
        publish_warnings.append(
            "Automated diff review was incomplete; inspect the diff carefully before publishing."
        )
    if not settings.GITHUB_WRITE_ENABLED:
        publish_warnings.append(
            "GitHub writes are disabled (GITHUB_WRITE_ENABLED=false); draft PR creation is blocked."
        )

    test_results = await _load_run_test_results(session, ver_artifact.run_id, ver_result)
    pr_inputs = PRContentInputs(
        task_id=str(task.id),
        run_id=str(ver_artifact.run_id),
        issue_number=task.issue_number,
        issue_title=task.issue_title or "",
        plan=plan_meta.plan,
        diff=diff_meta,
        verification=ver_result,
        test_runs=_build_pr_test_claims(test_results),
        base_branch=repo.default_branch,
        compare=compare_summary,
    )
    pr_title = build_pr_title(task.issue_number, task.issue_title)
    pr_body = build_pr_body(pr_inputs, max_chars=settings.PR_BODY_MAX_CHARS)
    clean_prefix = settings.PR_BRANCH_PREFIX.strip() or "agent/"
    if not clean_prefix.endswith("/"):
        clean_prefix = f"{clean_prefix}/"
    task_short = re.sub(r"[^a-z0-9]", "", str(task.id).lower())[:8] or "task"
    run_short = re.sub(r"[^a-z0-9]", "", str(ver_artifact.run_id).lower())[:8] or "run"
    branch_name = (
        pr_row.branch_name if pr_row is not None else f"{clean_prefix}{task_short}-{run_short}"
    )

    ver_hash = compute_canonical_hash(ver_result)
    diff_hash = _compute_diff_artifact_hash(diff_meta)

    return FinalReviewRead(
        task_id=task.id,
        run_id=ver_artifact.run_id,
        verdict=ver_result.outcome,
        reasons=list(ver_result.reasons),
        pr_preview=PRPreviewRead(
            title=pr_title,
            body=pr_body,
            branch_name=branch_name,
            base_branch=repo.default_branch,
            repository_full_name=f"{repo.owner}/{repo.name}",
        ),
        publish_warnings=publish_warnings,
        diff_hash=diff_hash,
        verification_hash=ver_hash,
        verification_result_hash=ver_hash,
        base_sha=diff_meta.base_sha,
        expires_at=approval.expires_at if approval is not None else None,
        github_write_enabled=settings.GITHUB_WRITE_ENABLED,
        approval=_to_plan_approval_summary(approval),
    )


@router.post("/{task_id}/final-review/decision", response_model=FinalReviewDecisionResponse)
async def decide_final_review(
    request: Request,
    task_id: UUID,
    payload: FinalReviewDecisionRequest,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
    task_enqueuer: TaskEnqueuerDep,
    redis: RedisClient,
) -> FinalReviewDecisionResponse:
    """Atomically record a human final-review decision and enqueue PR publishing."""
    await enforce_rate_limit(
        redis,
        bucket="decision:user",
        subject=str(current_user.id),
        limit=settings.RATE_LIMIT_DECISION_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )
    task = await _get_owned_task(session, task_id, current_user.id)

    normalized_comment: str | None = None
    if payload.comment is not None:
        stripped = payload.comment.strip()
        if len(stripped) > _PLAN_MAX_COMMENT_CHARS:
            _typed_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "invalid_comment",
                f"Comment must be {_PLAN_MAX_COMMENT_CHARS} characters or fewer",
            )
        normalized_comment = stripped if stripped else None

    ver_artifact = (
        await session.execute(
            select(Artifact)
            .join(TaskRun, Artifact.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Artifact.artifact_type == "verification_result",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if ver_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "verification_not_found",
            "Verification result not found",
        )

    diff_artifact = (
        await session.execute(
            select(Artifact)
            .where(
                Artifact.run_id == ver_artifact.run_id,
                Artifact.artifact_type == "code_diff",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if diff_artifact is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "diff_not_found",
            "Code diff artifact not found",
        )

    try:
        ver_result = VerificationResult.model_validate(ver_artifact.artifact_metadata)
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_artifact.artifact_metadata)
    except ValidationError:
        _typed_error(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "invalid_verification_artifact",
            "Stored verification or diff artifact failed schema validation",
        )

    expected_ver_hash = compute_canonical_hash(ver_result)
    expected_diff_hash = _compute_diff_artifact_hash(diff_meta)
    submitted_base_sha = payload.base_sha if payload.base_sha is not None else diff_meta.base_sha
    if (
        payload.diff_hash != expected_diff_hash
        or payload.verification_result_hash != expected_ver_hash
        or submitted_base_sha != diff_meta.base_sha
    ):
        _typed_error(
            status.HTTP_409_CONFLICT,
            "final_review_changed",
            "Submitted hashes or base_sha do not match current verification artifacts",
        )

    if ver_result.outcome == "needs_human_review":
        if payload.decision == "approve":
            _typed_error(
                status.HTTP_409_CONFLICT,
                "final_review_not_approvable",
                "Tasks in needs_human_review cannot be approved for PR creation",
            )
        if task.status == TaskStatus.CANCELLED and task.failure_reason == "FINAL_REVIEW_REJECTED":
            return FinalReviewDecisionResponse(
                approval_id=None,
                task_id=task.id,
                run_id=ver_artifact.run_id,
                diff_hash=expected_diff_hash,
                verification_result_hash=expected_ver_hash,
                base_sha=diff_meta.base_sha,
                status="rejected",
                decision="rejected",
                comment=normalized_comment,
                decided_by=current_user.id,
                decided_at=datetime.now(UTC),
            )
        if task.status != TaskStatus.AWAITING_HUMAN_REVIEW:
            _typed_error(
                status.HTTP_409_CONFLICT,
                "invalid_task_state",
                f"Cannot dismiss task in status {task.status.value}",
            )

        now = datetime.now(UTC)
        task.status = TaskStatus.CANCELLED
        task.failure_reason = "FINAL_REVIEW_REJECTED"
        task.current_stage = "needs_human_review"
        run = (
            await session.execute(select(TaskRun).where(TaskRun.id == ver_artifact.run_id))
        ).scalar_one_or_none()
        if run is not None:
            run.status = TaskStatus.CANCELLED
            if run.completed_at is None:
                run.completed_at = now
        session.add(
            AgentEvent(
                run_id=ver_artifact.run_id,
                agent="api",
                event_type="final_review_rejected",
                payload={
                    "task_id": str(task.id),
                    "outcome": "needs_human_review",
                    "action": payload.decision,
                    "decided_by": str(current_user.id),
                    "comment": normalized_comment,
                },
            )
        )
        await session.commit()
        await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)
        return FinalReviewDecisionResponse(
            approval_id=None,
            task_id=task.id,
            run_id=ver_artifact.run_id,
            diff_hash=expected_diff_hash,
            verification_result_hash=expected_ver_hash,
            base_sha=diff_meta.base_sha,
            status="rejected",
            decision="rejected",
            comment=normalized_comment,
            decided_by=current_user.id,
            decided_at=now,
            applied_at=now,
        )

    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.run_id == ver_artifact.run_id,
                Approval.approval_type == "final_review",
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        _typed_error(
            status.HTTP_409_CONFLICT,
            "approval_not_found",
            "No final_review approval gate exists for this task",
        )

    db_decision: StoredFinalReviewDecision = (
        "approved" if payload.decision == "approve" else "rejected"
    )
    update_stmt = (
        update(Approval)
        .where(
            Approval.id == approval.id,
            Approval.decision.is_(None),
            Approval.status == "pending",
            Approval.expires_at.is_not(None),
            Approval.expires_at > func.now(),
            Approval.diff_hash == payload.diff_hash,
            Approval.verification_result_hash == payload.verification_result_hash,
            Approval.base_sha == submitted_base_sha,
        )
        .values(
            decision=db_decision,
            status=db_decision,
            comment=normalized_comment,
            decided_by=current_user.id,
            decided_at=func.now(),
            updated_at=func.now(),
        )
        .returning(Approval)
    )
    updated_approval = (
        await session.execute(
            update_stmt,
            execution_options={"populate_existing": True},
        )
    ).scalar_one_or_none()

    if updated_approval is None:
        fresh = (
            await session.execute(
                select(Approval)
                .where(Approval.id == approval.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if fresh is None:
            _typed_error(
                status.HTTP_409_CONFLICT,
                "approval_not_found",
                "Final review approval record no longer exists",
            )
        if (
            fresh.diff_hash != payload.diff_hash
            or fresh.verification_result_hash != payload.verification_result_hash
            or fresh.base_sha != submitted_base_sha
        ):
            _typed_error(
                status.HTTP_409_CONFLICT,
                "final_review_changed",
                "Verification artifacts changed before the decision could be recorded",
            )
        if fresh.decision is not None:
            is_identical_replay = (
                fresh.decision == db_decision and (fresh.comment or None) == normalized_comment
            )
            if is_identical_replay:
                if fresh.applied_at is None:
                    try:
                        await task_enqueuer.enqueue_resume(fresh.run_id, fresh.id)
                    except Exception as exc:
                        _LOGGER.warning(
                            "final_review_resume_replay_enqueue_failed",
                            task_id=str(task.id),
                            run_id=str(fresh.run_id),
                            approval_id=str(fresh.id),
                            error_type=type(exc).__name__,
                        )
                return _to_final_review_response(task.id, fresh)

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "already_decided",
                    "message": f"Final review approval was already decided as {fresh.decision!r}",
                    "existing_decision": fresh.decision,
                },
            )
        if fresh.status == "expired" or (
            fresh.expires_at is not None and fresh.expires_at <= datetime.now(UTC)
        ):
            _typed_error(
                status.HTTP_409_CONFLICT,
                "approval_expired",
                "Final review approval window has expired",
            )
        _typed_error(
            status.HTTP_409_CONFLICT,
            "final_review_changed",
            "Final review approval is no longer pending",
        )

    session.add(
        AgentEvent(
            run_id=updated_approval.run_id,
            agent="api",
            event_type="final_review_decision_recorded",
            payload={
                "approval_id": str(updated_approval.id),
                "decision": updated_approval.decision,
                "diff_hash": updated_approval.diff_hash,
                "verification_result_hash": updated_approval.verification_result_hash,
                "base_sha": updated_approval.base_sha,
                "decided_by": str(current_user.id),
            },
        )
    )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="eval_service" if is_eval_service_actor(request) else "user",
        action="final_review_decision",
        target_type="task",
        target_id=str(task.id),
        result="success",
        metadata={"decision": payload.decision},
    )
    await session.commit()
    await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)

    try:
        await task_enqueuer.enqueue_resume(updated_approval.run_id, updated_approval.id)
    except Exception as exc:
        _LOGGER.error(
            "final_review_resume_enqueue_failed",
            task_id=str(task.id),
            run_id=str(updated_approval.run_id),
            approval_id=str(updated_approval.id),
            error_type=type(exc).__name__,
        )

    return _to_final_review_response(task.id, updated_approval)


async def _compute_base_behind_by(
    session: DbSession,
    github_client: GitHubClient | None,
    pr_row: PullRequest,
) -> int | None:
    if github_client is None:
        return None
    repo = (
        await session.execute(select(Repository).where(Repository.id == pr_row.repository_id))
    ).scalar_one_or_none()
    if repo is None:
        return None
    installation = (
        await session.execute(
            select(GitHubInstallation).where(GitHubInstallation.id == repo.installation_id)
        )
    ).scalar_one_or_none()
    if (
        installation is None
        or installation.suspended_at is not None
        or installation.deleted_at is not None
    ):
        return None
    try:
        cmp_res = await github_client.compare_commits(
            installation.installation_id,
            repo.owner,
            repo.name,
            base=pr_row.base_sha,
            head=pr_row.base_branch,
        )
        return cmp_res.behind_by
    except GitHubClientError:
        return None


@router.get("/{task_id}/pull-request", response_model=PullRequestRead)
async def get_task_pull_request(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    github_client: OptionalGitHubAppClient,
) -> PullRequestRead:
    """Return the PullRequest publish state and GitHub identifiers for a task."""
    await _get_owned_task(session, task_id, current_user.id)
    pr_row = (
        await session.execute(select(PullRequest).where(PullRequest.task_id == task_id))
    ).scalar_one_or_none()
    if pr_row is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "pull_request_not_found",
            "No pull request record found for this task",
        )
    behind_by = await _compute_base_behind_by(session, github_client, pr_row)
    return PullRequestRead.model_validate(pr_row).model_copy(update={"base_behind_by": behind_by})


@router.post("/{task_id}/pull-request/refresh", response_model=PullRequestRead)
async def refresh_task_pull_request(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    github_client: OptionalGitHubAppClient,
    redis: RedisClient,
) -> PullRequestRead:
    """Re-read tracked PR state from GitHub using read-only installation access."""
    await _get_owned_task(session, task_id, current_user.id)
    pr_row = (
        await session.execute(select(PullRequest).where(PullRequest.task_id == task_id))
    ).scalar_one_or_none()
    if pr_row is None or pr_row.pr_number is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "pull_request_not_found",
            "No GitHub pull request number is recorded for this task",
        )
    if github_client is None:
        _typed_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "github_not_configured",
            "GitHub client is not configured",
        )

    repo = (
        await session.execute(select(Repository).where(Repository.id == pr_row.repository_id))
    ).scalar_one()
    installation = (
        await session.execute(
            select(GitHubInstallation).where(GitHubInstallation.id == repo.installation_id)
        )
    ).scalar_one()

    try:
        gh_pr = await github_client.get_pull_request(
            installation.installation_id,
            repo.owner,
            repo.name,
            pr_row.pr_number,
        )
    except GitHubClientError as exc:
        _map_task_github_error(exc, context="pull_request")

    now = datetime.now(UTC)
    if gh_pr.merged:
        pr_row.pr_state = "merged"
        pr_row.merged_at = gh_pr.merged_at or pr_row.merged_at or now
    elif gh_pr.state == "closed":
        pr_row.pr_state = "closed"
    elif gh_pr.draft:
        pr_row.pr_state = "draft"
    else:
        pr_row.pr_state = "open"

    if gh_pr.head_sha and pr_row.commit_sha and gh_pr.head_sha != pr_row.commit_sha:
        pr_row.head_modified_externally = True
    pr_row.pr_url = str(gh_pr.html_url) if gh_pr.html_url else pr_row.pr_url
    pr_row.updated_at = now

    session.add(
        AgentEvent(
            run_id=pr_row.run_id,
            agent="api",
            event_type="pull_request_refreshed",
            payload={
                "pr_number": pr_row.pr_number,
                "pr_state": pr_row.pr_state,
                "head_modified_externally": pr_row.head_modified_externally,
                "merged_at": pr_row.merged_at.isoformat() if pr_row.merged_at else None,
            },
        )
    )
    await session.commit()
    await session.refresh(pr_row)
    await publish_stream_wakeup(redis, task_id=task_id, user_id=current_user.id)

    behind_by = await _compute_base_behind_by(session, github_client, pr_row)
    return PullRequestRead.model_validate(pr_row).model_copy(update={"base_behind_by": behind_by})


@router.post("/{task_id}/pull-request/retry", response_model=PullRequestRetryResponse)
async def retry_task_pull_request(
    request: Request,
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    task_enqueuer: TaskEnqueuerDep,
    redis: RedisClient,
) -> PullRequestRetryResponse:
    """Re-enqueue a parked PR publish attempt, or return the existing PR if completed."""
    task = await _get_owned_task(session, task_id, current_user.id)
    pr_row = (
        await session.execute(select(PullRequest).where(PullRequest.task_id == task_id))
    ).scalar_one_or_none()

    if task.status == TaskStatus.COMPLETED and pr_row is not None:
        return PullRequestRetryResponse(
            task_id=task.id,
            run_id=pr_row.run_id,
            status=task.status,
            current_stage=task.current_stage,
            enqueued=False,
            pull_request=PullRequestRead.model_validate(pr_row),
        )

    if task.status != TaskStatus.CREATING_PR or task.current_stage != "pr_retry_available":
        _typed_error(
            status.HTTP_409_CONFLICT,
            "pr_retry_not_available",
            "Pull request retry is only available when task is in CREATING_PR (pr_retry_available)",
        )

    if pr_row is None:
        _typed_error(
            status.HTTP_404_NOT_FOUND,
            "pull_request_not_found",
            "No pull request record found for this task",
        )

    approval = (
        await session.execute(
            select(Approval)
            .where(
                Approval.run_id == pr_row.run_id,
                Approval.approval_type == "final_review",
                Approval.decision == "approved",
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        _typed_error(
            status.HTTP_409_CONFLICT,
            "approval_not_found",
            "No approved final_review record exists for this task",
        )

    session.add(
        AgentEvent(
            run_id=pr_row.run_id,
            agent="api",
            event_type="pr_retry_requested",
            payload={
                "task_id": str(task.id),
                "pull_request_id": str(pr_row.id),
                "publish_state": pr_row.publish_state,
                "requested_by": str(current_user.id),
            },
        )
    )
    await record_audit_log(
        session,
        actor_user_id=current_user.id,
        actor_type="eval_service" if is_eval_service_actor(request) else "user",
        action="pr_retry",
        target_type="task",
        target_id=str(task.id),
        result="success",
    )
    await session.commit()
    await publish_stream_wakeup(redis, task_id=task.id, user_id=current_user.id)

    enqueued = True
    try:
        await task_enqueuer.enqueue_resume(pr_row.run_id, approval.id)
    except Exception as exc:
        enqueued = False
        _LOGGER.error(
            "pr_retry_enqueue_failed",
            task_id=str(task.id),
            run_id=str(pr_row.run_id),
            approval_id=str(approval.id),
            error_type=type(exc).__name__,
        )

    return PullRequestRetryResponse(
        task_id=task.id,
        run_id=pr_row.run_id,
        status=task.status,
        current_stage=task.current_stage,
        enqueued=enqueued,
        pull_request=PullRequestRead.model_validate(pr_row),
    )


@router.get("/{task_id}/report", response_model=TaskFinalReportRead)
async def get_task_report(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    github_client: OptionalGitHubAppClient,
) -> TaskFinalReportRead:
    """Return consolidated final report across issue, investigation, plan, verification, and PR."""
    task = await _get_owned_task(session, task_id, current_user.id)
    summaries, coding_summaries, verification_summaries = await _load_run_summaries(
        session, [task.id]
    )
    task_read = TaskRead.model_validate(task).model_copy(
        update={
            "run_summary": summaries.get(task.id, TaskRunSummary()),
            "coding_summary": coding_summaries.get(task.id),
            "verification_summary": verification_summaries.get(task.id),
        }
    )

    repo = (
        await session.execute(select(Repository).where(Repository.id == task.repository_id))
    ).scalar_one()
    runs = (
        (
            await session.execute(
                select(TaskRun)
                .where(TaskRun.task_id == task.id)
                .order_by(TaskRun.created_at.asc(), TaskRun.id.asc())
            )
        )
        .scalars()
        .all()
    )

    artifacts = (
        (
            await session.execute(
                select(Artifact)
                .join(TaskRun, Artifact.run_id == TaskRun.id)
                .where(TaskRun.task_id == task.id)
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            )
        )
        .scalars()
        .all()
    )
    latest_by_type: dict[str, Artifact] = {}
    for art in artifacts:
        if art.artifact_type not in latest_by_type:
            latest_by_type[art.artifact_type] = art

    investigation: InvestigationReport | None = None
    inv_art = latest_by_type.get("investigation_report")
    if inv_art is not None:
        try:
            investigation = InvestigationReport.model_validate(inv_art.artifact_metadata)
        except ValidationError:
            investigation = None

    plan_summary: ReportPlanSummary | None = None
    plan_art = latest_by_type.get("implementation_plan")
    if plan_art is not None:
        try:
            plan_meta = PlanArtifactMetadata.model_validate(plan_art.artifact_metadata)
            plan_approval = (
                await session.execute(
                    select(Approval)
                    .where(
                        Approval.run_id == plan_art.run_id,
                        Approval.approval_type == "plan_approval",
                        Approval.decision == "approved",
                    )
                    .order_by(Approval.decided_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            approver_login: str | None = None
            if plan_approval is not None and plan_approval.decided_by is not None:
                approver = (
                    await session.execute(select(User).where(User.id == plan_approval.decided_by))
                ).scalar_one_or_none()
                if approver is not None:
                    approver_login = approver.email
            plan_summary = ReportPlanSummary(
                version=plan_meta.version,
                plan=plan_meta.plan,
                approved_by_id=plan_approval.decided_by if plan_approval else None,
                approved_by_login=approver_login,
                approved_at=plan_approval.decided_at if plan_approval else None,
                approval_comment=plan_approval.comment if plan_approval else None,
            )
        except ValidationError:
            plan_summary = None

    changes: CodeDiffArtifactMetadata | None = None
    diff_art = latest_by_type.get("code_diff")
    if diff_art is not None:
        try:
            changes = CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)
        except ValidationError:
            changes = None

    verification: VerificationResult | None = None
    ver_art = latest_by_type.get("verification_result")
    if ver_art is not None:
        try:
            verification = VerificationResult.model_validate(ver_art.artifact_metadata)
        except ValidationError:
            verification = None

    test_run_id = ver_art.run_id if ver_art is not None else (runs[-1].id if runs else None)
    test_results: list[TestRunResult] = (
        await _load_run_test_results(session, test_run_id, verification)
        if test_run_id is not None
        else []
    )

    pr_row = (
        await session.execute(select(PullRequest).where(PullRequest.task_id == task_id))
    ).scalar_one_or_none()
    pr_read: PullRequestRead | None = None
    if pr_row is not None:
        behind_by = await _compute_base_behind_by(session, github_client, pr_row)
        pr_read = PullRequestRead.model_validate(pr_row).model_copy(
            update={"base_behind_by": behind_by}
        )

    total_input = 0
    total_output = 0
    total_reasoning = 0
    total_tokens = 0
    if runs:
        llm_events: list[dict[str, Any]] = list(
            (
                await session.execute(
                    select(AgentEvent.payload).where(
                        AgentEvent.run_id.in_([r.id for r in runs]),
                        AgentEvent.event_type == "llm_call",
                    )
                )
            )
            .scalars()
            .all()
        )
        for ev_payload in llm_events:
            if not isinstance(ev_payload, dict):
                continue
            inp = _coerce_int(ev_payload.get("input_tokens"))
            out = _coerce_int(ev_payload.get("output_tokens"))
            reas = _coerce_int(ev_payload.get("reasoning_tokens"))
            tot = (
                _coerce_int(ev_payload.get("total_tokens"))
                if ev_payload.get("total_tokens") is not None
                else inp + out
            )
            total_input += inp
            total_output += out
            total_reasoning += reas
            total_tokens += tot

    started_times = [r.started_at for r in runs if r.started_at is not None]
    completed_times = [r.completed_at for r in runs if r.completed_at is not None]
    duration_seconds: float | None = None
    if started_times and completed_times:
        duration_seconds = max(0.0, (max(completed_times) - min(started_times)).total_seconds())

    failures: list[str] = []
    if task.failure_reason:
        failures.append(f"Task failure: {task.failure_reason}")
    if pr_row is not None and pr_row.failure_reason:
        detail = f" ({pr_row.last_error})" if pr_row.last_error else ""
        failures.append(f"Pull request failure: {pr_row.failure_reason}{detail}")
    if verification is not None and verification.outcome == "needs_human_review":
        failures.extend(verification.reasons)

    warnings: list[str] = []
    if plan_art is not None:
        try:
            pm = PlanArtifactMetadata.model_validate(plan_art.artifact_metadata)
            warnings.extend(pm.validation.warnings)
        except ValidationError:
            pass
    if verification is not None and verification.review_report is not None:
        if verification.review_report.review_incomplete:
            warnings.append("Automated review was incomplete.")
        for risk in (
            *verification.review_report.correctness_risks,
            *verification.review_report.security_risks,
        ):
            warnings.append(f"Review risk ({risk.severity}): {risk.description}")
    if pr_row is not None and pr_row.head_modified_externally:
        warnings.append("Pull request branch was modified externally on GitHub.")

    return TaskFinalReportRead(
        task=task_read,
        repository=RepositoryRead.model_validate(repo),
        investigation=investigation,
        plan=plan_summary,
        changes=changes,
        test_runs=test_results,
        verification=verification,
        pull_request=pr_read,
        totals=ReportTotals(
            total_tokens=total_tokens,
            input_tokens=total_input,
            output_tokens=total_output,
            reasoning_tokens=total_reasoning,
            duration_seconds=duration_seconds,
        ),
        failures=list(dict.fromkeys(failures)),
        warnings=list(dict.fromkeys(warnings)),
    )
