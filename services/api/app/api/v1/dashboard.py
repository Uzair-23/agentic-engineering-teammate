from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter
from shared_schemas import FailureReason
from sqlalchemy import and_, case, func, or_, select

from app.api.deps import AppSettings, CurrentUser, DbSession
from app.api.v1.tasks import _load_run_summaries
from app.models import (
    Approval,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
)
from app.schemas import TaskRead, TaskRunSummary
from app.schemas.dashboard import (
    AttentionKind,
    DashboardAttentionItem,
    DashboardMetrics30d,
    DashboardPullRequestItem,
    DashboardRepositorySummary,
    DashboardSummaryResponse,
    FailureReasonCount,
)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])

_OPEN_TASK_STATUSES: tuple[TaskStatus, ...] = (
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


def _evaluate_repo_support(
    repo: Repository,
    *,
    supported_languages: list[str],
    max_size_mb: int,
) -> tuple[bool, str | None]:
    if repo.archived:
        return False, "Repository is archived"
    if repo.size_kb > max_size_mb * 1024:
        return False, f"Repository exceeds {max_size_mb} MB size limit"
    if repo.language is not None and repo.language.strip().lower() not in supported_languages:
        return False, f"Language '{repo.language}' is outside MVP Python support"
    return True, None


def _classify_attention_kind(task: Task) -> AttentionKind | None:
    if task.status == TaskStatus.AWAITING_PLAN_APPROVAL:
        return "plan_approval"
    if task.status == TaskStatus.AWAITING_HUMAN_REVIEW:
        if task.current_stage == "ANALYZING":
            return "needs_clarification"
        return "final_review"
    if task.status == TaskStatus.CREATING_PR and task.current_stage == "pr_retry_available":
        return "retryable_pr_failure"
    return None


def _parse_failure_reason(value: str | None) -> FailureReason | None:
    if not value:
        return None
    try:
        return FailureReason(value)
    except ValueError:
        return None


@router.get("/summary", response_model=DashboardSummaryResponse)
async def get_dashboard_summary(
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> DashboardSummaryResponse:
    """Return repositories, attention items, recent tasks/PRs, and 30-day metrics in one call."""
    # 1. Connected repositories with open task counts.
    open_count_expr = func.sum(case((Task.status.in_(_OPEN_TASK_STATUSES), 1), else_=0))
    repo_rows = (
        await session.execute(
            select(Repository, func.coalesce(open_count_expr, 0))
            .join(GitHubInstallation, Repository.installation_id == GitHubInstallation.id)
            .outerjoin(
                Task,
                and_(Task.repository_id == Repository.id, Task.created_by == current_user.id),
            )
            .where(
                GitHubInstallation.user_id == current_user.id,
                GitHubInstallation.deleted_at.is_(None),
                Repository.is_active.is_(True),
            )
            .group_by(Repository.id)
            .order_by(Repository.owner.asc(), Repository.name.asc())
        )
    ).all()

    repositories: list[DashboardRepositorySummary] = []
    for row in repo_rows:
        repo: Repository = row[0]
        open_count = int(row[1] or 0)
        supported, unsupported_reason = _evaluate_repo_support(
            repo,
            supported_languages=settings.SUPPORTED_LANGUAGES,
            max_size_mb=settings.REPO_MAX_SIZE_MB,
        )
        repositories.append(
            DashboardRepositorySummary(
                id=repo.id,
                owner=repo.owner,
                name=repo.name,
                default_branch=repo.default_branch,
                language=repo.language,
                archived=repo.archived,
                size_kb=repo.size_kb,
                synced_at=repo.synced_at,
                supported=supported,
                unsupported_reason=unsupported_reason,
                open_task_count=open_count,
                is_demo=repo.is_demo,
            )
        )

    # 2. Tasks needing the user's attention with expiry times.
    attention_candidates = (
        (
            await session.execute(
                select(Task)
                .where(
                    Task.created_by == current_user.id,
                    or_(
                        Task.status.in_(
                            (
                                TaskStatus.AWAITING_PLAN_APPROVAL,
                                TaskStatus.AWAITING_HUMAN_REVIEW,
                            )
                        ),
                        and_(
                            Task.status == TaskStatus.CREATING_PR,
                            Task.current_stage == "pr_retry_available",
                        ),
                    ),
                )
                .order_by(Task.updated_at.desc())
                .limit(50)
            )
        )
        .scalars()
        .all()
    )

    pending_approvals_by_task: dict[UUID, Approval] = {}
    if attention_candidates:
        candidate_ids = [t.id for t in attention_candidates]
        approval_rows = (
            await session.execute(
                select(TaskRun.task_id, Approval)
                .join(Approval, Approval.run_id == TaskRun.id)
                .where(
                    TaskRun.task_id.in_(candidate_ids),
                    Approval.status == "pending",
                    Approval.decision.is_(None),
                )
                .order_by(Approval.created_at.desc())
            )
        ).all()
        for t_id, approval in approval_rows:
            if t_id not in pending_approvals_by_task:
                pending_approvals_by_task[t_id] = approval

    attention_tasks: list[DashboardAttentionItem] = []
    for task in attention_candidates:
        kind = _classify_attention_kind(task)
        if kind is None:
            continue
        pending = pending_approvals_by_task.get(task.id)
        attention_tasks.append(
            DashboardAttentionItem(
                task_id=task.id,
                repository_id=task.repository_id,
                issue_number=task.issue_number,
                issue_title=task.issue_title,
                status=task.status,
                current_stage=task.current_stage,
                attention_kind=kind,
                approval_id=pending.id if pending is not None else None,
                expires_at=pending.expires_at if pending is not None else None,
                failure_reason=_parse_failure_reason(task.failure_reason),
                updated_at=task.updated_at,
                is_demo=task.is_demo,
            )
        )

    # 3. Recent tasks.
    recent_task_rows = (
        (
            await session.execute(
                select(Task)
                .where(Task.created_by == current_user.id)
                .order_by(Task.created_at.desc(), Task.id.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    summaries, coding_summaries, verification_summaries = await _load_run_summaries(
        session, [row.id for row in recent_task_rows]
    )
    recent_tasks = [
        TaskRead.model_validate(row).model_copy(
            update={
                "run_summary": summaries.get(row.id, TaskRunSummary()),
                "coding_summary": coding_summaries.get(row.id),
                "verification_summary": verification_summaries.get(row.id),
            }
        )
        for row in recent_task_rows
    ]

    # 4. Recent pull requests with live state.
    pr_rows = (
        (
            await session.execute(
                select(PullRequest)
                .join(Task, PullRequest.task_id == Task.id)
                .where(Task.created_by == current_user.id)
                .order_by(PullRequest.updated_at.desc())
                .limit(10)
            )
        )
        .scalars()
        .all()
    )
    recent_pull_requests = [
        DashboardPullRequestItem(
            id=pr.id,
            task_id=pr.task_id,
            repository_id=pr.repository_id,
            branch_name=pr.branch_name,
            pr_number=pr.pr_number,
            pr_url=pr.pr_url,
            pr_state=pr.pr_state,
            publish_state=pr.publish_state,
            failure_reason=_parse_failure_reason(pr.failure_reason),
            updated_at=pr.updated_at,
            merged_at=pr.merged_at,
        )
        for pr in pr_rows
    ]

    # 5. 30-day metrics with explicit denominators.
    cutoff = datetime.now(UTC) - timedelta(days=30)

    tasks_started = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Task)
                .where(Task.created_by == current_user.id, Task.created_at >= cutoff)
            )
        ).scalar_one()
    )
    tasks_completed = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.created_by == current_user.id,
                    Task.created_at >= cutoff,
                    Task.status == TaskStatus.COMPLETED,
                )
            )
        ).scalar_one()
    )
    tasks_failed = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.created_by == current_user.id,
                    Task.created_at >= cutoff,
                    Task.status == TaskStatus.FAILED,
                )
            )
        ).scalar_one()
    )
    tasks_cancelled = int(
        (
            await session.execute(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.created_by == current_user.id,
                    Task.created_at >= cutoff,
                    Task.status == TaskStatus.CANCELLED,
                )
            )
        ).scalar_one()
    )
    plans_approved = int(
        (
            await session.execute(
                select(func.count(func.distinct(TaskRun.task_id)))
                .select_from(Approval)
                .join(TaskRun, Approval.run_id == TaskRun.id)
                .join(Task, TaskRun.task_id == Task.id)
                .where(
                    Task.created_by == current_user.id,
                    Approval.approval_type == "plan",
                    Approval.decision == "approved",
                    Approval.decided_at >= cutoff,
                )
            )
        ).scalar_one()
    )
    prs_created = int(
        (
            await session.execute(
                select(func.count())
                .select_from(PullRequest)
                .join(Task, PullRequest.task_id == Task.id)
                .where(
                    Task.created_by == current_user.id,
                    PullRequest.pr_number.is_not(None),
                    PullRequest.created_at >= cutoff,
                )
            )
        ).scalar_one()
    )
    failure_group_rows = (
        await session.execute(
            select(Task.failure_reason, func.count())
            .where(
                Task.created_by == current_user.id,
                Task.created_at >= cutoff,
                Task.status == TaskStatus.FAILED,
            )
            .group_by(Task.failure_reason)
            .order_by(func.count().desc())
        )
    ).all()
    failures_by_reason = [
        FailureReasonCount(
            failure_reason=_parse_failure_reason(reason) or reason,
            count=int(cnt),
        )
        for reason, cnt in failure_group_rows
    ]

    return DashboardSummaryResponse(
        repositories=repositories,
        attention_tasks=attention_tasks,
        recent_tasks=recent_tasks,
        recent_pull_requests=recent_pull_requests,
        metrics_30d=DashboardMetrics30d(
            window_days=30,
            tasks_started=tasks_started,
            plans_approved=plans_approved,
            prs_created=prs_created,
            tasks_completed=tasks_completed,
            tasks_failed=tasks_failed,
            tasks_cancelled=tasks_cancelled,
            failures_by_reason=failures_by_reason,
        ),
    )
