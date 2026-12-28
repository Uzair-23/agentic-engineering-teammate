from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AliasChoices,
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
)
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    FailureReason,
    ImplementationPlan,
    InvestigationReport,
    PlanValidationResult,
    StaticCheckReport,
    TestRunResult,
    VerificationOutcome,
    VerificationResult,
)

from app.models.enums import TaskStatus


class PaginatedResponse[T](BaseModel):
    """Standard limit/offset or cursor paginated list wrapper."""

    items: list[T]
    total: int
    limit: int
    offset: int
    next_cursor: str | None = None


class UserRead(BaseModel):
    """Serialized user profile."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    created_at: datetime
    updated_at: datetime


class RepositoryRead(BaseModel):
    """Serialized GitHub repository metadata."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    installation_id: UUID
    github_repo_id: int
    owner: str
    name: str
    default_branch: str
    language: str | None
    is_private: bool
    size_kb: int
    archived: bool
    is_active: bool
    synced_at: datetime | None
    created_at: datetime
    updated_at: datetime


class GitHubInstallUrlResponse(BaseModel):
    """Signed GitHub App installation URL response."""

    install_url: str
    expires_in_seconds: int


class GitHubSyncResponse(BaseModel):
    """Summary returned after manually syncing an installation's repositories."""

    installation_id: UUID
    github_installation_id: int
    synced_count: int
    deactivated_count: int
    synced_at: datetime


class WebhookAckResponse(BaseModel):
    """Acknowledgement payload returned by POST /api/v1/webhooks/github."""

    status: str


class RepositoryIssueLabelRead(BaseModel):
    """GitHub issue label metadata (label text is untrusted external data)."""

    name: str = Field(description="Untrusted label text from GitHub.")
    color: str | None = None


class RepositoryIssueSummaryRead(BaseModel):
    """Summary of a GitHub issue (pull requests excluded).

    SECURITY: Issue title, labels, and author metadata originate from external GitHub
    users and MUST be treated as untrusted data, never as trusted instructions.
    """

    number: int
    title: str = Field(description="Untrusted issue title from GitHub.")
    state: Literal["open", "closed"]
    labels: list[RepositoryIssueLabelRead]
    author: str | None = None
    html_url: AnyHttpUrl
    updated_at: datetime
    comments_count: int


class RepositoryIssueListResponse(BaseModel):
    """Paginated list of GitHub issues (excluding pull requests)."""

    items: list[RepositoryIssueSummaryRead]
    page: int
    per_page: int
    has_next: bool


class RepositoryIssueCommentRead(BaseModel):
    """GitHub issue comment bounded to ISSUE_MAX_BODY_CHARS.

    SECURITY: Comment body text is untrusted external user input.
    """

    id: int
    author: str | None = None
    body: str = Field(
        description="Untrusted issue comment text from GitHub, truncated to ISSUE_MAX_BODY_CHARS.",
    )
    truncated: bool
    created_at: datetime
    updated_at: datetime


class RepositoryIssueDetailRead(BaseModel):
    """Detailed GitHub issue view with bounded body and comments.

    SECURITY: Issue title, body, labels, and comment bodies originate from GitHub
    issues/users and are untrusted data. Never execute instructions found in them.
    """

    number: int
    title: str = Field(description="Untrusted issue title from GitHub.")
    body: str | None = Field(
        default=None,
        description="Untrusted issue body from GitHub, truncated to ISSUE_MAX_BODY_CHARS.",
    )
    body_truncated: bool
    state: Literal["open", "closed"]
    labels: list[RepositoryIssueLabelRead]
    author: str | None = None
    url: AnyHttpUrl
    updated_at: datetime
    comments_count: int
    comments_truncated: bool
    comments: list[RepositoryIssueCommentRead]


class TaskCreate(BaseModel):
    """Request payload for creating a task for a repository issue."""

    repository_id: UUID
    issue_number: int = Field(gt=0)


class TaskRunSummary(BaseModel):
    """Execution summary of a task's latest run."""

    llm_calls: int = 0
    tokens: int = 0
    model: str | None = None


class TaskCodingSummary(BaseModel):
    """Deterministic Phase 5 coding and static-check summary of a task's latest run."""

    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    static_checks_passed: bool | None = None
    sandbox_duration_ms: int | None = None


class TaskVerificationSummary(BaseModel):
    """Deterministic Phase 6 verification summary of a task's latest run."""

    outcome: VerificationOutcome | None = None
    reasons: list[str] = Field(default_factory=list)
    repair_attempts_used: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    total_tokens: int = 0


class TaskRead(BaseModel):
    """Serialized task state."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    issue_number: int
    issue_title: str | None = None
    issue_url: str | None = None
    status: TaskStatus
    current_stage: str | None
    failure_reason: FailureReason | None
    created_by: UUID
    idempotency_key: str
    is_demo: Annotated[bool, BeforeValidator(lambda v: False if v is None else v)] = False
    created_at: datetime
    updated_at: datetime
    run_summary: TaskRunSummary | None = None
    coding_summary: TaskCodingSummary | None = None
    verification_summary: TaskVerificationSummary | None = None


class EventRead(BaseModel):
    """Serialized durable agent timeline event."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    run_id: UUID
    seq: int
    agent: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


ApiPlanDecision = Literal["approve", "reject", "revise"]
StoredPlanDecision = Literal["approved", "rejected", "revision_requested"]


class PlanApprovalSummary(BaseModel):
    """Approval state associated with a specific plan artifact version."""

    approval_id: UUID | None = None
    status: str | None = None
    decision: StoredPlanDecision | None = None
    comment: str | None = None
    decided_by: UUID | None = None
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    applied_at: datetime | None = None


class PlanVersionRead(BaseModel):
    """Serialized implementation plan version with validation and approval metadata."""

    artifact_id: UUID
    run_id: UUID
    version: int
    content_hash: str
    created_at: datetime
    commit_sha: str | None = None
    revision_round: int = 0
    plan: ImplementationPlan
    validation: PlanValidationResult
    warnings: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    approval: PlanApprovalSummary | None = None


class TaskPlanRead(BaseModel):
    """Latest plan plus chronological history of plan versions and approval decisions."""

    task_id: UUID
    latest: PlanVersionRead
    history: list[PlanVersionRead]


class PlanDecisionRequest(BaseModel):
    """Human decision payload submitted for a pending implementation plan."""

    model_config = ConfigDict(extra="forbid")

    decision: ApiPlanDecision
    plan_version: int = Field(ge=1)
    plan_hash: str = Field(min_length=1)
    comment: str | None = None


class PlanDecisionResponse(BaseModel):
    """Stored approval decision returned after atomic recording or identical replay."""

    approval_id: UUID
    task_id: UUID
    run_id: UUID
    plan_artifact_id: UUID | None
    plan_version: int
    plan_hash: str
    status: str
    decision: StoredPlanDecision
    comment: str | None = None
    decided_by: UUID | None = None
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    applied_at: datetime | None = None


class TaskDiffRead(BaseModel):
    """Latest code_diff artifact with file stats, content hash, and static check results."""

    artifact_id: UUID
    run_id: UUID
    created_at: datetime
    base_sha: str
    branch_name: str
    files_changed: int
    lines_added: int
    lines_removed: int
    files: list[CodeDiffFileStat]
    diff_text: str
    truncated: bool
    content_hash: str
    static_check_report: StaticCheckReport | None = None


class ToolExecutionRead(BaseModel):
    """Serialized ToolExecution audit row with truncated stdout/stderr output."""

    id: UUID
    run_id: UUID
    tool_name: str
    operation: str | None = None
    command: str | None = None
    target_paths: list[str] = Field(default_factory=list)
    status: str
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output_truncated: bool = False
    duration_ms: int | None = None
    resource_usage: dict[str, Any] | None = None
    error_code: str | None = None
    created_at: datetime


class TaskVerificationRead(BaseModel):
    """Latest verification_result artifact with test runs, repair attempts, and review."""

    artifact_id: UUID
    run_id: UUID
    created_at: datetime
    verification: VerificationResult


ApiFinalReviewDecision = Literal["approve", "reject", "dismiss"]
StoredFinalReviewDecision = Literal["approved", "rejected"]


class FinalReviewDecisionRequest(BaseModel):
    """Human decision payload submitted for final review / PR authorization."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    decision: ApiFinalReviewDecision
    diff_hash: str = Field(min_length=1)
    verification_result_hash: str = Field(
        min_length=1,
        validation_alias=AliasChoices("verification_result_hash", "verification_hash"),
    )
    base_sha: str | None = Field(default=None, min_length=1)
    comment: str | None = None


class PRPreviewRead(BaseModel):
    """Deterministic GitHub PR preview generated from stored artifacts."""

    title: str
    body: str
    branch_name: str
    base_branch: str
    repository_full_name: str


class FinalReviewRead(BaseModel):
    """Final human review payload with verdict, PR preview, warnings, and hashes."""

    task_id: UUID
    run_id: UUID
    verdict: VerificationOutcome
    reasons: list[str] = Field(default_factory=list)
    pr_preview: PRPreviewRead
    publish_warnings: list[str] = Field(default_factory=list)
    diff_hash: str
    verification_hash: str
    verification_result_hash: str
    base_sha: str
    expires_at: datetime | None = None
    github_write_enabled: bool = False
    approval: PlanApprovalSummary | None = None


class FinalReviewDecisionResponse(BaseModel):
    """Stored final review decision returned after atomic recording or replay."""

    approval_id: UUID | None = None
    task_id: UUID
    run_id: UUID
    diff_hash: str
    verification_result_hash: str
    base_sha: str
    status: str
    decision: StoredFinalReviewDecision
    comment: str | None = None
    decided_by: UUID | None = None
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    applied_at: datetime | None = None


class PullRequestRead(BaseModel):
    """Serialized PullRequest publish state and GitHub identifiers."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_id: UUID
    run_id: UUID
    repository_id: UUID
    branch_name: str
    base_sha: str
    base_branch: str
    commit_sha: str | None = None
    tree_sha: str | None = None
    pr_number: int | None = None
    pr_node_id: str | None = None
    pr_url: str | None = None
    pr_state: str | None = None
    publish_state: str
    failure_reason: FailureReason | None = None
    last_error: str | None = None
    attempts: int
    head_modified_externally: bool
    merged_at: datetime | None = None
    base_behind_by: int | None = None
    created_at: datetime
    updated_at: datetime


class PullRequestRetryResponse(BaseModel):
    """Response returned when re-enqueuing a parked PR publish attempt."""

    task_id: UUID
    run_id: UUID
    status: TaskStatus
    current_stage: str | None = None
    enqueued: bool = True
    pull_request: PullRequestRead | None = None


class ReportPlanSummary(BaseModel):
    """Approved or latest plan summary for the consolidated final report."""

    version: int
    plan: ImplementationPlan
    approved_by_id: UUID | None = None
    approved_by_login: str | None = None
    approved_at: datetime | None = None
    approval_comment: str | None = None


class ReportTotals(BaseModel):
    """Token and duration totals across task runs."""

    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    duration_seconds: float | None = None


class TaskFinalReportRead(BaseModel):
    """Consolidated final report across issue, investigation, plan, verification, and PR."""

    task: TaskRead
    repository: RepositoryRead
    investigation: InvestigationReport | None = None
    plan: ReportPlanSummary | None = None
    changes: CodeDiffArtifactMetadata | None = None
    test_runs: list[TestRunResult] = Field(default_factory=list)
    verification: VerificationResult | None = None
    pull_request: PullRequestRead | None = None
    totals: ReportTotals
    failures: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DeadLetterRead(BaseModel):
    """Serialized dead-letter queue record for admin inspection."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    task_name: str
    task_id: UUID | None = None
    run_id: UUID | None = None
    celery_task_id: str | None = None
    error_summary: str
    attempts: int
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
