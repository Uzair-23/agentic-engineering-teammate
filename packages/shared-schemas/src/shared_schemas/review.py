"""Structured diff review, deterministic pre-checks, and final verification schemas (Phase 6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RiskSeverity = Literal["low", "medium", "high"]
CoverageAnswer = Literal["yes", "no", "unclear"]
VerificationOutcome = Literal["ready_for_review", "needs_human_review"]


class _StrictReviewModel(BaseModel):
    """Base model forbidding extra fields for strict review and verification schemas."""

    model_config = ConfigDict(extra="forbid")


class UnrelatedChange(_StrictReviewModel):
    """File modification flagged as unrelated to the approved plan."""

    file: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class ReviewRisk(_StrictReviewModel):
    """Correctness or security risk identified during diff review."""

    description: str = Field(min_length=1)
    severity: RiskSeverity
    file: str | None = None
    line_range: str | None = None
    verified: bool = True


class TestCoverageAssessment(_StrictReviewModel):
    """Assessment of whether tests cover the reported behavior."""

    covers_reported_behavior: CoverageAnswer
    cited_tests: list[str] = Field(default_factory=list)
    reasoning: str = Field(min_length=1)


class ReviewReport(_StrictReviewModel):
    """Structured LLM diff review report (verified deterministically post-call)."""

    matches_plan: bool
    unrelated_changes: list[UnrelatedChange] = Field(default_factory=list)
    correctness_risks: list[ReviewRisk] = Field(default_factory=list)
    security_risks: list[ReviewRisk] = Field(default_factory=list)
    test_coverage: TestCoverageAssessment
    missing_evidence: list[str] = Field(default_factory=list)
    summary: str = Field(min_length=1)
    review_incomplete: bool = False


class DeterministicPreChecks(_StrictReviewModel):
    """Deterministic facts computed from the diff before invoking the review LLM."""

    files_outside_plan_scope: list[str] = Field(default_factory=list)
    new_dependencies_added: list[str] = Field(default_factory=list)
    ci_docker_manifest_changes: list[str] = Field(default_factory=list)
    source_without_test_changes: bool = False
    whitespace_only_churn_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    secret_hits: list[str] = Field(default_factory=list)
    files_changed: int = Field(default=0, ge=0)
    insertions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)


class RepairAttemptRecord(_StrictReviewModel):
    """Audit summary of a single bounded repair attempt."""

    attempt: int = Field(ge=1)
    code_edits_artifact_id: str | None = None
    code_diff_artifact_id: str | None = None
    failures_before: int = Field(default=0, ge=0)
    failures_after: int = Field(default=0, ge=0)
    tokens_used: int = Field(default=0, ge=0)
    llm_calls: int = Field(default=0, ge=0)
    duration_s: float = Field(default=0.0, ge=0.0)
    result: str = Field(min_length=1)


class VerificationResult(_StrictReviewModel):
    """Final Phase 6 verification artifact stored for human review."""

    outcome: VerificationOutcome
    reasons: list[str] = Field(default_factory=list)
    test_runs: list[dict[str, Any]] = Field(default_factory=list)
    repair_attempts: list[RepairAttemptRecord] = Field(default_factory=list)
    review_report: ReviewReport | None = None
    pre_checks: DeterministicPreChecks | None = None
    base_sha: str = Field(min_length=1)
    diff_hash: str | None = None
