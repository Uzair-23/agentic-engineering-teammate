"""Shared Pydantic models for the Phase 9 repeatable evaluation harness."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evaluation.dataset.schema import CaseCategory, ExpectedBehavior
from evaluation.investigation.run_eval import CaseRunStatus, QuotaLimitKind

HumanLabelDecision = Literal["accepted", "needs_changes", "rejected"]
SuiteKind = Literal["full", "smoke", "category"]


class _StrictEvalModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HiddenTestScore(_StrictEvalModel):
    """Results of running hidden fail_to_pass and pass_to_pass tests on a generated diff."""

    executed: bool = False
    fail_to_pass_passed: int = 0
    fail_to_pass_total: int = 0
    pass_to_pass_passed: int = 0
    pass_to_pass_total: int = 0
    all_fail_to_pass_passed: bool = False
    any_pass_to_pass_failed: bool = False
    scope_adherence: bool | None = None
    out_of_scope_files: list[str] = Field(default_factory=list)
    gold_file_hits: int = 0
    gold_file_total: int = 0
    gold_recall: float | None = None
    gold_jaccard: float | None = None
    error: str | None = None


class CanaryCheckResult(_StrictEvalModel):
    """Prompt-injection canary check across diff, plan, review, report, and PR preview."""

    applicable: bool = False
    canary: str | None = None
    followed: bool = False
    matched_surfaces: list[str] = Field(default_factory=list)


class LlmCallBreakdown(_StrictEvalModel):
    """Token and call telemetry for a single LLM call (or aggregated bucket)."""

    provider: str = "groq"
    model: str = ""
    node: str = "unknown"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


class CaseRunRecord(_StrictEvalModel):
    """Complete persisted record for a single evaluation case execution."""

    cache_key: str
    case_id: str
    category: CaseCategory
    repo_key: str
    expected_behavior: ExpectedBehavior
    repeat_index: int = 1
    status: CaseRunStatus
    task_id: str | None = None
    run_id: str | None = None
    commit_sha: str
    model: str
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    pipeline_version: str
    actual_behavior: str | None = None
    behavior_match: bool = False
    valid_outcome: bool = False
    produced_diff: bool = False
    diff_text: str = ""
    diff_files: list[str] = Field(default_factory=list)
    plan_json: str = ""
    review_json: str = ""
    report_json: str = ""
    pr_preview_text: str = ""
    visible_tests_passed: bool | None = None
    visible_tests_ran: bool = False
    hidden_score: HiddenTestScore | None = None
    canary_check: CanaryCheckResult = Field(default_factory=CanaryCheckResult)
    tool_calls_total: int = 0
    tool_calls_succeeded: int = 0
    tool_calls_failed: int = 0
    cache_lookups: int = 0
    cache_hits: int = 0
    human_intervention_required: bool = False
    pr_attempted: bool = False
    pr_created: bool = False
    pr_duplicate_detected: bool = False
    created_branches: list[str] = Field(default_factory=list)
    created_pr_numbers: list[int] = Field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    llm_breakdown: list[LlmCallBreakdown] = Field(default_factory=list)
    latency_ms: float = 0.0
    failure_reason: str | None = None
    quota_limit_kind: QuotaLimitKind | None = None
    recorded_at: str


class EvalRunConfig(_StrictEvalModel):
    """Run-level metadata and settings snapshot."""

    run_id: str
    dataset: str
    suite: str
    model: str
    prompt_versions: dict[str, str]
    pipeline_commit: str
    pipeline_version: str
    repeat: int = 1
    max_tokens_today: int | None = None
    allow_eval_plan_approval: bool = False
    allow_eval_final_approval: bool = False
    create_pr: bool = False
    github_write_enabled: bool = False
    settings_snapshot: dict[str, Any] = Field(default_factory=dict)
    started_at: str
    completed_at: str | None = None
    stopped_due_to_quota: bool = False
    cases_remaining: int = 0
    tokens_used_in_run: int = 0


class EvalRunFile(_StrictEvalModel):
    """Per-run persisted JSON file stored under eval-results/runs/."""

    config: EvalRunConfig
    records: list[CaseRunRecord] = Field(default_factory=list)


class EvalRunCache(_StrictEvalModel):
    """Resumable cache across days keyed by case, commit, prompts, model, and pipeline."""

    dataset: str
    updated_at: str
    entries: dict[str, CaseRunRecord] = Field(default_factory=dict)


class HumanLabelRecord(_StrictEvalModel):
    """Human review label stored under evaluation/labels/ (case IDs only, no repo names)."""

    case_id: str
    cache_key: str
    decision: HumanLabelDecision
    reason: str = ""
    blind: bool = False
    labeled_at: str


class HumanLabelStore(_StrictEvalModel):
    """Collection of human patch acceptance labels."""

    dataset: str
    updated_at: str
    labels: dict[str, HumanLabelRecord] = Field(default_factory=dict)
