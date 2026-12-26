from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field
from shared_schemas import FailureReason, FailureReasonInfo

from app.models.enums import TaskStatus
from app.schemas.api import TaskRead

AttentionKind = Literal[
    "plan_approval",
    "final_review",
    "retryable_pr_failure",
    "needs_clarification",
]


class FailureReasonsResponse(BaseModel):
    """Catalog of all canonical failure reasons."""

    items: list[FailureReasonInfo]


class DashboardRepositorySummary(BaseModel):
    """Repository readiness, sync status, and open task count."""

    id: UUID
    owner: str
    name: str
    default_branch: str
    language: str | None = None
    archived: bool = False
    size_kb: int = 0
    synced_at: datetime | None = None
    supported: bool
    unsupported_reason: str | None = None
    open_task_count: int = 0
    is_demo: bool = False


class DashboardAttentionItem(BaseModel):
    """Task requiring human action or retry."""

    task_id: UUID
    repository_id: UUID
    issue_number: int
    issue_title: str | None = None
    status: TaskStatus
    current_stage: str | None = None
    attention_kind: AttentionKind
    approval_id: UUID | None = None
    expires_at: datetime | None = None
    failure_reason: FailureReason | None = None
    updated_at: datetime
    is_demo: bool = False


class DashboardPullRequestItem(BaseModel):
    """Pull request summary for the dashboard."""

    id: UUID
    task_id: UUID
    repository_id: UUID
    branch_name: str
    pr_number: int | None = None
    pr_url: str | None = None
    pr_state: str | None = None
    publish_state: str
    failure_reason: FailureReason | None = None
    updated_at: datetime
    merged_at: datetime | None = None


class FailureReasonCount(BaseModel):
    """Failure count grouped by failure_reason."""

    failure_reason: FailureReason | str | None = None
    count: int


class DashboardMetrics30d(BaseModel):
    """30-day task, plan, PR, and failure counts with explicit denominators."""

    window_days: int = 30
    tasks_started: int = 0
    plans_approved: int = 0
    prs_created: int = 0
    tasks_completed: int = 0
    tasks_failed: int = 0
    tasks_cancelled: int = 0
    failures_by_reason: list[FailureReasonCount] = Field(default_factory=list)


class DashboardSummaryResponse(BaseModel):
    """Single-call aggregate payload for the developer dashboard."""

    repositories: list[DashboardRepositorySummary]
    attention_tasks: list[DashboardAttentionItem]
    recent_tasks: list[TaskRead]
    recent_pull_requests: list[DashboardPullRequestItem]
    metrics_30d: DashboardMetrics30d


class LlmUsageBreakdownItem(BaseModel):
    """Aggregated LLM call metrics for a single node or model."""

    key: str
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    latency_ms: int = 0
    estimated_cost_usd: float | None = None


class StageDurationItem(BaseModel):
    """Total duration spent in a workflow stage."""

    stage: str
    duration_ms: int = 0


class TaskUsageResponse(BaseModel):
    """Per-node, per-model, and per-stage usage breakdown for one task."""

    task_id: UUID
    total_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    total_latency_ms: int = 0
    estimated_cost_usd: float | None = None
    by_node: list[LlmUsageBreakdownItem] = Field(default_factory=list)
    by_model: list[LlmUsageBreakdownItem] = Field(default_factory=list)
    stage_durations: list[StageDurationItem] = Field(default_factory=list)


class LlmModelLimits(BaseModel):
    """Configured rate/token limits for a model."""

    rpm: int
    rpd: int
    tpm: int
    tpd: int


class LlmModelUsage24h(BaseModel):
    """24-hour local estimate of LLM usage for a model alongside configured limits."""

    model: str
    role: str | None = None
    requests_24h: int = 0
    input_tokens_24h: int = 0
    output_tokens_24h: int = 0
    reasoning_tokens_24h: int = 0
    total_tokens_24h: int = 0
    limits: LlmModelLimits | None = None


class LlmUsage24hResponse(BaseModel):
    """24-hour local LLM usage estimate across models."""

    is_local_estimate: Literal[True] = True
    label: Literal["local_estimate"] = "local_estimate"
    window_hours: int = 24
    models: list[LlmModelUsage24h] = Field(default_factory=list)
