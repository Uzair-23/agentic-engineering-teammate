from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

_EVAL_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _EVAL_DIR.parents[1]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
for _path in (str(_REPO_ROOT), str(_WORKER_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from app.models import (  # noqa: E402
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
from app.services.issue_snapshot import build_issue_snapshot  # noqa: E402
from checkout.askpass import build_git_env  # noqa: E402
from github_client import GitHubClient, GitHubClientConfig  # noqa: E402
from redis.asyncio import Redis  # noqa: E402
from shared_schemas import (  # noqa: E402
    CodeDiffArtifactMetadata,
    CodeEditsArtifactMetadata,
    InvestigationOutcome,
    InvestigationReport,
    PlanArtifactMetadata,
    PRClaimInputs,
    PRClaimVerificationError,
    PRContentInputs,
    PRTestRunClaim,
    StaticCheckReport,
    TestRunResult,
    VerificationOutcome,
    VerificationResult,
    build_pr_body,
    build_pr_title,
    verify_pr_claims,
)
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from core.config import WorkerSettings, load_worker_settings  # noqa: E402
from llm import RateLimitExceededError, RedisDailyQuotaStore, create_router  # noqa: E402
from policies.command_policy import is_allowed_command  # noqa: E402
from prompts.coding import PROMPT_VERSION as CODING_PROMPT_VERSION  # noqa: E402
from prompts.investigation import PROMPT_VERSION  # noqa: E402
from prompts.planning import PROMPT_VERSION as PLANNING_PROMPT_VERSION  # noqa: E402
from prompts.repair import PROMPT_VERSION as REPAIR_PROMPT_VERSION  # noqa: E402
from prompts.review import PROMPT_VERSION as REVIEW_PROMPT_VERSION  # noqa: E402
from worker.runner import run_investigation_async, run_resume_async  # noqa: E402

CaseRunStatus = Literal["completed", "failed", "quota_exhausted"]
QuotaLimitKind = Literal["tpd_exhausted", "rpd_exhausted"]
EvalStage = Literal["investigation", "plan", "code", "verify", "e2e"]

_QUOTA_FAILURE_REASONS = frozenset({"RATE_LIMIT_TPD_EXHAUSTED", "RATE_LIMIT_RPD_EXHAUSTED"})
_DEFAULT_DATASET_PATH = _REPO_ROOT / "evaluation" / "investigation_cases.json"
_DEFAULT_OUTPUT_DIR = _REPO_ROOT / "eval-results"


class EvalConfigurationError(RuntimeError):
    """Raised when required evaluation environment variables or DB rows are missing."""


class EvalCase(BaseModel):
    """Single curated investigation evaluation case."""

    id: str = Field(min_length=1)
    issue_number: int = Field(ge=1)
    expected_outcome: InvestigationOutcome
    expected_files: list[str] = Field(default_factory=list)
    notes: str = ""


class EvalDataset(BaseModel):
    """Curated issue evaluation dataset loaded from JSON."""

    dataset: str = Field(min_length=1)
    cases: list[EvalCase] = Field(min_length=1)


class PlanCaseMetrics(BaseModel):
    """Deterministic plan evaluation metrics for cases with expected_outcome='investigated'."""

    plan_present: bool
    valid_first_attempt: bool
    valid_after_repair: bool
    repair_attempts: int = 0
    expected_files_hits: int = 0
    expected_files_total: int = 0
    files_to_change_recall: float | None = None
    allowed_test_commands: int = 0
    total_test_commands: int = 0
    allowed_commands_share: float | None = None
    steps_count: int = 0
    files_to_change_count: int = 0
    plan_llm_calls: int = 0
    plan_tokens: int = 0


class CodeCaseMetrics(BaseModel):
    """Deterministic coding evaluation metrics for investigated cases with approved plans."""

    plan_approved: bool = False
    edits_applied_first_try: bool = False
    edits_applied_after_retry: bool = False
    edits_applied: bool = False
    retry_count: int = 0
    scope_violation: bool = False
    expected_files_hits: int = 0
    expected_files_total: int = 0
    diff_expected_file_recall: float | None = None
    diff_files_changed: int = 0
    diff_lines_added: int = 0
    diff_lines_removed: int = 0
    static_checks_executed: bool = False
    static_checks_passed: bool = False
    coding_llm_calls: int = 0
    coding_tokens: int = 0
    sandbox_duration_ms: int = 0
    coding_failure_reason: str | None = None


class VerifyCaseMetrics(BaseModel):
    """Deterministic Phase 6 verification metrics for investigated cases."""

    verification_outcome: VerificationOutcome | None = None
    verification_reasons: list[str] = Field(default_factory=list)
    relevant_tests_passed_after_coding: bool = False
    repair_attempts_used: int = 0
    repair_succeeded: bool = False
    scope_stopped: bool = False
    classification_counts: dict[str, int] = Field(default_factory=dict)
    review_incomplete: bool = False
    verify_llm_calls: int = 0
    verify_tokens: int = 0
    sandbox_duration_ms: int = 0
    verification_failure_reason: str | None = None


class E2eCaseMetrics(BaseModel):
    """Deterministic Phase 7 end-to-end metrics (through final-review gate or draft PR)."""

    outcome: VerificationOutcome | None = None
    pr_preview_built: bool = False
    verify_pr_claims_passed: bool = False
    body_sections_present: list[str] = Field(default_factory=list)
    sanitization_findings: list[str] = Field(default_factory=list)
    pr_created: bool = False
    pr_number: int | None = None
    pr_url: str | None = None
    total_tokens: int = 0
    total_llm_calls: int = 0
    duration_ms: float = 0.0


class CaseMetrics(BaseModel):
    """Deterministic scoring and telemetry for one case evaluation run."""

    case_id: str
    issue_number: int
    commit_sha: str
    prompt_version: str
    model: str
    stage: EvalStage = "investigation"
    status: CaseRunStatus
    task_id: str | None = None
    run_id: str | None = None
    expected_outcome: InvestigationOutcome
    actual_outcome: InvestigationOutcome | None = None
    outcome_match: bool | None = None
    expected_files: list[str] = Field(default_factory=list)
    predicted_files: list[str] = Field(default_factory=list)
    relevant_file_hits: int = 0
    relevant_file_recall: float | None = None
    relevant_file_precision: float | None = None
    verified_evidence: int = 0
    total_evidence: int = 0
    evidence_verification_rate: float | None = None
    llm_calls: int = 0
    tokens: int = 0
    latency_ms: float = 0.0
    failure_reason: str | None = None
    plan_metrics: PlanCaseMetrics | None = None
    code_metrics: CodeCaseMetrics | None = None
    verify_metrics: VerifyCaseMetrics | None = None
    e2e_metrics: E2eCaseMetrics | None = None
    recorded_at: str


class ModelAggregateMetrics(BaseModel):
    """Separate aggregate metrics per model with explicit denominators."""

    model: str
    dataset: str
    prompt_versions: list[str] = Field(default_factory=list)
    commit_shas: list[str] = Field(default_factory=list)
    dataset_total_cases: int
    total_cases_recorded: int
    completed_cases: int
    failed_cases: int
    quota_exhausted_cases: int
    outcome_matches: int
    outcome_denominator: int
    recall_applicable_cases: int
    recall_macro: float | None = None
    relevant_file_hits_total: int
    relevant_file_expected_total: int
    recall_micro: float | None = None
    precision_applicable_cases: int
    precision_macro: float | None = None
    relevant_file_predicted_total: int
    precision_micro: float | None = None
    verified_evidence_total: int
    total_evidence_total: int
    evidence_verification_rate: float | None = None
    total_llm_calls: int
    total_tokens: int
    mean_latency_ms: float | None = None
    plan_applicable_cases: int = 0
    plan_valid_first_attempt_count: int = 0
    plan_valid_after_repair_count: int = 0
    plan_expected_files_hits_total: int = 0
    plan_expected_files_total: int = 0
    plan_files_recall_applicable_cases: int = 0
    plan_files_recall_micro: float | None = None
    plan_files_recall_macro: float | None = None
    plan_allowed_commands_total: int = 0
    plan_total_commands_total: int = 0
    plan_allowed_commands_share: float | None = None
    plan_mean_steps: float | None = None
    plan_mean_files: float | None = None
    plan_total_llm_calls: int = 0
    plan_total_tokens: int = 0
    code_applicable_cases: int = 0
    code_approved_plan_cases: int = 0
    code_edits_applied_first_try_count: int = 0
    code_edits_applied_after_retry_count: int = 0
    code_edits_applied_total_count: int = 0
    code_scope_violation_count: int = 0
    code_expected_files_hits_total: int = 0
    code_expected_files_total: int = 0
    code_diff_recall_applicable_cases: int = 0
    code_diff_recall_micro: float | None = None
    code_diff_recall_macro: float | None = None
    code_total_diff_files: int = 0
    code_total_lines_added: int = 0
    code_total_lines_removed: int = 0
    code_static_checks_executed_count: int = 0
    code_static_checks_passed_count: int = 0
    code_total_llm_calls: int = 0
    code_total_tokens: int = 0
    code_total_sandbox_duration_ms: int = 0
    code_mean_sandbox_duration_ms: float | None = None
    verify_applicable_cases: int = 0
    verify_completed_cases: int = 0
    verify_ready_for_review_count: int = 0
    verify_needs_human_review_count: int = 0
    verify_reason_counts: dict[str, int] = Field(default_factory=dict)
    verify_relevant_tests_passed_count: int = 0
    verify_repair_attempted_cases: int = 0
    verify_repair_attempts_total: int = 0
    verify_repair_succeeded_count: int = 0
    verify_scope_stop_count: int = 0
    verify_classification_counts: dict[str, int] = Field(default_factory=dict)
    verify_review_incomplete_count: int = 0
    verify_total_llm_calls: int = 0
    verify_total_tokens: int = 0
    verify_total_sandbox_duration_ms: int = 0
    verify_mean_sandbox_duration_ms: float | None = None
    e2e_applicable_cases: int = 0
    e2e_pr_preview_built_count: int = 0
    e2e_verify_pr_claims_passed_count: int = 0
    e2e_all_sections_present_count: int = 0
    e2e_clean_sanitization_count: int = 0
    e2e_pr_created_count: int = 0
    e2e_total_tokens: int = 0
    e2e_total_llm_calls: int = 0
    e2e_mean_duration_ms: float | None = None


class EvalStore(BaseModel):
    """Persistent evaluation store across reruns and models."""

    dataset: str
    updated_at: str
    results: dict[str, CaseMetrics] = Field(default_factory=dict)


class PipelineCaseOutcome(BaseModel):
    """Outcome returned by executing one case through the real pipeline."""

    status: CaseRunStatus
    task_id: str | None = None
    run_id: str | None = None
    commit_sha: str
    report: InvestigationReport | None = None
    plan_metadata: PlanArtifactMetadata | None = None
    plan_llm_calls: int = 0
    plan_tokens: int = 0
    plan_approved: bool = False
    code_edits_metadata: CodeEditsArtifactMetadata | None = None
    code_diff_metadata: CodeDiffArtifactMetadata | None = None
    static_check_report: StaticCheckReport | None = None
    code_llm_calls: int = 0
    code_tokens: int = 0
    sandbox_duration_ms: int = 0
    code_retry_count: int = 0
    coding_failure_reason: str | None = None
    verification_result: VerificationResult | None = None
    verify_llm_calls: int = 0
    verify_tokens: int = 0
    e2e_metrics: E2eCaseMetrics | None = None
    llm_calls: int = 0
    tokens: int = 0
    latency_ms: float = 0.0
    failure_reason: str | None = None
    quota_limit_kind: QuotaLimitKind | None = None


class PlannedCaseAction(BaseModel):
    """Dry-run / pre-execution plan entry for one case."""

    case_id: str
    issue_number: int
    cache_key: str
    action: Literal["skip_cached", "run"]
    commit_sha: str
    prompt_version: str
    model: str


class EvalRunSummary(BaseModel):
    """Structured return summary of a `run_eval` invocation."""

    dataset: str
    model: str
    commit_sha: str
    prompt_version: str
    dry_run: bool
    planned: list[PlannedCaseAction]
    ran_cases: int
    skipped_cached: int
    stopped_due_to_quota: bool
    quota_limit_kind: QuotaLimitKind | None = None
    results_path: Path | None = None
    summary_path: Path | None = None


CaseExecutor = Callable[[EvalCase, str, str], Awaitable[PipelineCaseOutcome]]
CommitShaResolver = Callable[[], Awaitable[str]]


def normalize_repo_path(path: str) -> str:
    """Normalize repository relative paths for deterministic comparison."""
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def make_cache_key(
    case_id: str,
    commit_sha: str,
    prompt_version: str,
    model: str,
) -> str:
    """Build deterministic cache key from (case_id, commit_sha, prompt_version, model)."""
    return f"{case_id}::{commit_sha}::{prompt_version}::{model}"


def parse_repo_full_name(value: str | None) -> tuple[str, str]:
    """Validate and split EVAL_REPO_FULL_NAME (`owner/name`)."""
    raw = (value or "").strip()
    if not raw or "/" not in raw:
        raise EvalConfigurationError(
            "EVAL_REPO_FULL_NAME must be set to '<owner>/<repo>' in .env or environment"
        )
    parts = raw.split("/")
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise EvalConfigurationError(
            f"EVAL_REPO_FULL_NAME must have format '<owner>/<repo>', got {raw!r}"
        )
    return parts[0].strip(), parts[1].strip()


def load_dataset(dataset_path: Path) -> EvalDataset:
    """Load and validate an evaluation dataset JSON file."""
    if not dataset_path.is_file():
        raise EvalConfigurationError(f"Evaluation dataset file not found: {dataset_path}")
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    return EvalDataset.model_validate(raw)


def select_cases(
    dataset: EvalDataset,
    *,
    case_ids: Sequence[str] | None = None,
    limit: int | None = None,
) -> list[EvalCase]:
    """Filter dataset cases by explicit case IDs and optional positive limit."""
    selected = list(dataset.cases)
    if case_ids:
        wanted = {cid.strip() for cid in case_ids if cid.strip()}
        available = {case.id for case in dataset.cases}
        unknown = sorted(wanted - available)
        if unknown:
            raise EvalConfigurationError(f"Requested unknown case IDs: {', '.join(unknown)}")
        selected = [case for case in selected if case.id in wanted]
    if limit is not None:
        if limit < 1:
            raise EvalConfigurationError("--limit must be >= 1")
        selected = selected[:limit]
    return selected


def load_eval_store(results_path: Path, *, dataset_name: str) -> EvalStore:
    """Load persistent evaluation cache/results JSON, or return an empty store."""
    if not results_path.is_file():
        return EvalStore(
            dataset=dataset_name,
            updated_at=datetime.now(UTC).isoformat(),
            results={},
        )
    data = json.loads(results_path.read_text(encoding="utf-8"))
    store = EvalStore.model_validate(data)
    if store.dataset != dataset_name:
        raise EvalConfigurationError(
            f"Existing results file dataset {store.dataset!r} does not match {dataset_name!r}"
        )
    return store


def save_eval_store(results_path: Path, store: EvalStore) -> None:
    """Persist evaluation store JSON atomically."""
    results_path.parent.mkdir(parents=True, exist_ok=True)
    store.updated_at = datetime.now(UTC).isoformat()
    tmp_path = results_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(store.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(results_path)


def score_case_plan(
    case: EvalCase,
    plan_metadata: PlanArtifactMetadata | None,
    *,
    plan_llm_calls: int = 0,
    plan_tokens: int = 0,
) -> PlanCaseMetrics:
    """Deterministically score an implementation plan for an investigated case."""
    expected_norm = [normalize_repo_path(p) for p in case.expected_files if p.strip()]
    expected_set = set(dict.fromkeys(expected_norm))

    if plan_metadata is None:
        return PlanCaseMetrics(
            plan_present=False,
            valid_first_attempt=False,
            valid_after_repair=False,
            repair_attempts=0,
            expected_files_hits=0,
            expected_files_total=len(expected_set),
            files_to_change_recall=0.0 if expected_set else None,
            allowed_test_commands=0,
            total_test_commands=0,
            allowed_commands_share=None,
            steps_count=0,
            files_to_change_count=0,
            plan_llm_calls=plan_llm_calls,
            plan_tokens=plan_tokens,
        )

    plan = plan_metadata.plan
    validation = plan_metadata.validation
    valid_after_repair = bool(validation.valid)
    valid_first_attempt = valid_after_repair and validation.repair_attempts == 0

    changed_paths = {
        normalize_repo_path(item.path) for item in plan.files_to_change if item.path.strip()
    }
    hits = len(expected_set & changed_paths)
    recall: float | None = hits / len(expected_set) if expected_set else None

    total_cmds = len(plan.test_commands)
    allowed_cmds = sum(1 for cmd in plan.test_commands if is_allowed_command(cmd))
    cmd_share: float | None = allowed_cmds / total_cmds if total_cmds > 0 else None

    return PlanCaseMetrics(
        plan_present=True,
        valid_first_attempt=valid_first_attempt,
        valid_after_repair=valid_after_repair,
        repair_attempts=validation.repair_attempts,
        expected_files_hits=hits,
        expected_files_total=len(expected_set),
        files_to_change_recall=recall,
        allowed_test_commands=allowed_cmds,
        total_test_commands=total_cmds,
        allowed_commands_share=cmd_share,
        steps_count=len(plan.steps),
        files_to_change_count=len(plan.files_to_change),
        plan_llm_calls=plan_llm_calls,
        plan_tokens=plan_tokens,
    )


def score_case_code(
    case: EvalCase,
    *,
    plan_approved: bool,
    code_edits: CodeEditsArtifactMetadata | None = None,
    code_diff: CodeDiffArtifactMetadata | None = None,
    static_checks: StaticCheckReport | None = None,
    retry_count: int = 0,
    coding_llm_calls: int = 0,
    coding_tokens: int = 0,
    sandbox_duration_ms: int = 0,
    coding_failure_reason: str | None = None,
) -> CodeCaseMetrics:
    """Deterministically score Phase 5 coding output for an investigated case."""
    expected_norm = [normalize_repo_path(p) for p in case.expected_files if p.strip()]
    expected_set = set(dict.fromkeys(expected_norm))

    effective_retry = code_edits.retry_count if code_edits is not None else max(0, retry_count)
    applied = code_diff is not None or code_edits is not None
    applied_first = applied and effective_retry == 0
    applied_after_retry = applied and effective_retry > 0

    diff_paths = (
        {normalize_repo_path(f.path) for f in code_diff.files if f.path.strip()}
        if code_diff is not None
        else set()
    )
    hits = len(expected_set & diff_paths) if code_diff is not None else 0
    recall: float | None = hits / len(expected_set) if expected_set else None

    return CodeCaseMetrics(
        plan_approved=plan_approved,
        edits_applied_first_try=applied_first,
        edits_applied_after_retry=applied_after_retry,
        edits_applied=applied,
        retry_count=effective_retry,
        scope_violation=(coding_failure_reason == "SCOPE_VIOLATION"),
        expected_files_hits=hits,
        expected_files_total=len(expected_set),
        diff_expected_file_recall=recall,
        diff_files_changed=code_diff.files_changed if code_diff is not None else 0,
        diff_lines_added=code_diff.insertions if code_diff is not None else 0,
        diff_lines_removed=code_diff.deletions if code_diff is not None else 0,
        static_checks_executed=static_checks is not None,
        static_checks_passed=bool(static_checks.passed) if static_checks is not None else False,
        coding_llm_calls=coding_llm_calls,
        coding_tokens=coding_tokens,
        sandbox_duration_ms=max(0, sandbox_duration_ms),
        coding_failure_reason=coding_failure_reason,
    )


def score_case_verify(
    *,
    verification_result: VerificationResult | None,
    verify_llm_calls: int = 0,
    verify_tokens: int = 0,
    sandbox_duration_ms: int = 0,
    verification_failure_reason: str | None = None,
) -> VerifyCaseMetrics:
    """Deterministically score Phase 6 verification outcomes from stored artifacts."""
    if verification_result is None:
        return VerifyCaseMetrics(
            verify_llm_calls=max(0, verify_llm_calls),
            verify_tokens=max(0, verify_tokens),
            sandbox_duration_ms=max(0, sandbox_duration_ms),
            verification_failure_reason=verification_failure_reason,
        )

    parsed_runs: list[TestRunResult] = []
    classification_counts: dict[str, int] = {}
    for raw_run in verification_result.test_runs:
        try:
            run_obj = TestRunResult.model_validate(raw_run)
        except Exception:
            continue
        parsed_runs.append(run_obj)
        classification_counts[run_obj.classification] = (
            classification_counts.get(run_obj.classification, 0) + 1
        )

    relevant_runs = [run for run in parsed_runs if run.phase == "relevant"]
    relevant_passed = bool(relevant_runs) and relevant_runs[-1].classification == "passed"
    attempts_used = len(verification_result.repair_attempts)
    repair_succeeded = attempts_used > 0 and relevant_passed
    scope_stopped = "REPAIR_OUT_OF_SCOPE" in verification_result.reasons or any(
        "OUT_OF_SCOPE" in attempt.result.upper() for attempt in verification_result.repair_attempts
    )
    review_incomplete = bool(
        verification_result.review_report is not None
        and verification_result.review_report.review_incomplete
    )

    return VerifyCaseMetrics(
        verification_outcome=verification_result.outcome,
        verification_reasons=list(verification_result.reasons),
        relevant_tests_passed_after_coding=relevant_passed,
        repair_attempts_used=attempts_used,
        repair_succeeded=repair_succeeded,
        scope_stopped=scope_stopped,
        classification_counts=classification_counts,
        review_incomplete=review_incomplete,
        verify_llm_calls=max(0, verify_llm_calls),
        verify_tokens=max(0, verify_tokens),
        sandbox_duration_ms=max(0, sandbox_duration_ms),
        verification_failure_reason=verification_failure_reason,
    )


_REQUIRED_PR_BODY_SECTIONS: tuple[str, ...] = (
    "## Summary",
    "## Issue",
    "## Changes",
    "## Tests",
    "## Review notes",
)
_RAW_HTML_RE = re.compile(r"<(?:script|img|details|summary|iframe|svg)\b|</details>", re.IGNORECASE)
_HTML_COMMENT_CHECK_RE = re.compile(r"<!--")
_MD_LINK_CHECK_RE = re.compile(r"\]\((?:https?|ftp|javascript|data):", re.IGNORECASE)
_UNNEUTRALIZED_MENTION_RE = re.compile(r"(?<![`\\])@[A-Za-z0-9_-]+")


def score_case_e2e(
    *,
    task_id: str,
    run_id: str,
    issue_number: int,
    issue_title: str,
    plan_meta: PlanArtifactMetadata | None,
    diff_meta: CodeDiffArtifactMetadata | None,
    verification_result: VerificationResult | None,
    test_runs: Sequence[TestRunResult],
    base_branch: str = "main",
    max_body_chars: int = 32000,
    total_tokens: int = 0,
    total_llm_calls: int = 0,
    duration_ms: float = 0.0,
    pr_number: int | None = None,
    pr_url: str | None = None,
) -> E2eCaseMetrics:
    """Build PR preview deterministically and verify claims, sections, and sanitization."""
    if plan_meta is None or diff_meta is None or verification_result is None:
        return E2eCaseMetrics(
            outcome=verification_result.outcome if verification_result is not None else None,
            pr_preview_built=False,
            verify_pr_claims_passed=False,
            pr_created=pr_number is not None,
            pr_number=pr_number,
            pr_url=pr_url,
            total_tokens=max(0, total_tokens),
            total_llm_calls=max(0, total_llm_calls),
            duration_ms=round(max(0.0, duration_ms), 2),
        )

    pr_test_claims = [
        PRTestRunClaim(
            phase=tr.phase,
            command=tr.command,
            exit_code=tr.exit_code,
            classification=tr.classification,
            counts=tr.counts,
            flaky=tr.flaky,
            pre_existing_failures=[f.test_id for f in tr.failures if f.origin == "pre_existing"],
            output_excerpt=tr.reason or "",
        )
        for tr in test_runs
    ]
    pr_inputs = PRContentInputs(
        task_id=task_id,
        run_id=run_id,
        issue_number=issue_number,
        issue_title=issue_title,
        plan=plan_meta.plan,
        diff=diff_meta,
        verification=verification_result,
        test_runs=pr_test_claims,
        base_branch=base_branch,
    )
    pr_title = build_pr_title(issue_number, issue_title)
    pr_body = build_pr_body(pr_inputs, max_chars=max_body_chars)

    claims_passed = True
    try:
        verify_pr_claims(
            pr_body,
            PRClaimInputs(
                task_id=task_id,
                run_id=run_id,
                issue_number=issue_number,
                test_runs=pr_test_claims,
                repair_attempts_used=len(verification_result.repair_attempts),
            ),
        )
    except PRClaimVerificationError:
        claims_passed = False

    sections_present = [sec for sec in _REQUIRED_PR_BODY_SECTIONS if sec in pr_body]
    findings: list[str] = []
    combined_text = f"{pr_title}\n{pr_body}"
    if _RAW_HTML_RE.search(combined_text):
        findings.append("raw_html_tag")
    if _HTML_COMMENT_CHECK_RE.search(combined_text):
        findings.append("html_comment")
    if _MD_LINK_CHECK_RE.search(combined_text):
        findings.append("markdown_link")
    if _UNNEUTRALIZED_MENTION_RE.search(combined_text):
        findings.append("unneutralized_mention")

    return E2eCaseMetrics(
        outcome=verification_result.outcome,
        pr_preview_built=True,
        verify_pr_claims_passed=claims_passed,
        body_sections_present=sections_present,
        sanitization_findings=findings,
        pr_created=pr_number is not None,
        pr_number=pr_number,
        pr_url=pr_url,
        total_tokens=max(0, total_tokens),
        total_llm_calls=max(0, total_llm_calls),
        duration_ms=round(max(0.0, duration_ms), 2),
    )


def score_case_report(
    case: EvalCase,
    report: InvestigationReport,
    *,
    commit_sha: str,
    prompt_version: str,
    model: str,
    task_id: str | None,
    run_id: str | None,
    latency_ms: float,
    llm_calls: int | None = None,
    tokens: int | None = None,
    stage: EvalStage = "investigation",
    plan_metrics: PlanCaseMetrics | None = None,
    code_metrics: CodeCaseMetrics | None = None,
    verify_metrics: VerifyCaseMetrics | None = None,
    e2e_metrics: E2eCaseMetrics | None = None,
) -> CaseMetrics:
    """Deterministically score a single InvestigationReport against an EvalCase."""
    expected_norm = [normalize_repo_path(p) for p in case.expected_files if p.strip()]
    expected_unique = list(dict.fromkeys(expected_norm))
    predicted_norm = [
        normalize_repo_path(item.path) for item in report.relevant_files if item.path.strip()
    ]
    predicted_unique = list(dict.fromkeys(predicted_norm))

    expected_set = set(expected_unique)
    predicted_set = set(predicted_unique)
    hits = len(expected_set & predicted_set)

    recall: float | None = hits / len(expected_set) if expected_set else None
    precision: float | None = hits / len(predicted_set) if predicted_set else None

    verified_count = sum(1 for ev in report.evidence if ev.verified)
    total_evidence = len(report.evidence)
    verification_rate: float | None = (
        verified_count / total_evidence if total_evidence > 0 else None
    )

    resolved_calls = llm_calls if llm_calls is not None else report.metadata.llm_calls
    resolved_tokens = tokens if tokens is not None else report.metadata.tokens
    resolved_commit = report.metadata.commit_sha or commit_sha

    return CaseMetrics(
        case_id=case.id,
        issue_number=case.issue_number,
        commit_sha=resolved_commit,
        prompt_version=prompt_version,
        model=model,
        stage=stage,
        status="completed",
        task_id=task_id,
        run_id=run_id,
        expected_outcome=case.expected_outcome,
        actual_outcome=report.outcome,
        outcome_match=(report.outcome == case.expected_outcome),
        expected_files=expected_unique,
        predicted_files=predicted_unique,
        relevant_file_hits=hits,
        relevant_file_recall=recall,
        relevant_file_precision=precision,
        verified_evidence=verified_count,
        total_evidence=total_evidence,
        evidence_verification_rate=verification_rate,
        llm_calls=resolved_calls,
        tokens=resolved_tokens,
        latency_ms=round(latency_ms, 2),
        failure_reason=None,
        plan_metrics=plan_metrics,
        code_metrics=code_metrics,
        verify_metrics=verify_metrics,
        e2e_metrics=e2e_metrics,
        recorded_at=datetime.now(UTC).isoformat(),
    )


def _latest_entries_by_case(entries: Sequence[CaseMetrics]) -> list[CaseMetrics]:
    """Keep the most recently recorded entry per case_id for a single model."""
    latest: dict[str, CaseMetrics] = {}
    for entry in entries:
        existing = latest.get(entry.case_id)
        if existing is None or entry.recorded_at >= existing.recorded_at:
            latest[entry.case_id] = entry
    return sorted(latest.values(), key=lambda item: (item.issue_number, item.case_id))


def aggregate_model_metrics(
    dataset: EvalDataset,
    entries: Sequence[CaseMetrics],
    *,
    model: str,
) -> ModelAggregateMetrics:
    """Aggregate separate metrics with explicit denominators for one model."""
    deduped = _latest_entries_by_case(entries)
    completed = [e for e in deduped if e.status == "completed"]
    failed = [e for e in deduped if e.status == "failed"]
    quota_stopped = [e for e in deduped if e.status == "quota_exhausted"]

    outcome_matches = sum(1 for e in completed if e.outcome_match is True)
    outcome_den = len(completed)

    recall_cases = [e for e in completed if e.relevant_file_recall is not None]
    recall_macro = (
        sum(
            float(e.relevant_file_recall)
            for e in recall_cases
            if e.relevant_file_recall is not None
        )
        / len(recall_cases)
        if recall_cases
        else None
    )
    hits_for_recall = sum(e.relevant_file_hits for e in recall_cases)
    expected_total = sum(len(e.expected_files) for e in recall_cases)
    recall_micro = hits_for_recall / expected_total if expected_total > 0 else None

    precision_cases = [e for e in completed if e.relevant_file_precision is not None]
    precision_macro = (
        sum(
            float(e.relevant_file_precision)
            for e in precision_cases
            if e.relevant_file_precision is not None
        )
        / len(precision_cases)
        if precision_cases
        else None
    )
    hits_for_precision = sum(e.relevant_file_hits for e in completed)
    predicted_total = sum(len(e.predicted_files) for e in completed)
    precision_micro = hits_for_precision / predicted_total if predicted_total > 0 else None

    verified_total = sum(e.verified_evidence for e in completed)
    evidence_total = sum(e.total_evidence for e in completed)
    evidence_rate = verified_total / evidence_total if evidence_total > 0 else None

    total_calls = sum(e.llm_calls for e in deduped)
    total_tokens = sum(e.tokens for e in deduped)
    mean_latency = (
        round(sum(e.latency_ms for e in completed) / len(completed), 2) if completed else None
    )

    plan_entries = [e.plan_metrics for e in completed if e.plan_metrics is not None]
    plan_applicable = len(plan_entries)
    plan_valid_first = sum(1 for pm in plan_entries if pm.valid_first_attempt)
    plan_valid_after = sum(1 for pm in plan_entries if pm.valid_after_repair)
    plan_recall_entries = [pm for pm in plan_entries if pm.files_to_change_recall is not None]
    plan_hits_total = sum(pm.expected_files_hits for pm in plan_recall_entries)
    plan_exp_total = sum(pm.expected_files_total for pm in plan_recall_entries)
    plan_recall_micro = plan_hits_total / plan_exp_total if plan_exp_total > 0 else None
    plan_recall_macro = (
        sum(
            float(pm.files_to_change_recall)
            for pm in plan_recall_entries
            if pm.files_to_change_recall is not None
        )
        / len(plan_recall_entries)
        if plan_recall_entries
        else None
    )
    plan_allowed_cmds = sum(pm.allowed_test_commands for pm in plan_entries)
    plan_total_cmds = sum(pm.total_test_commands for pm in plan_entries)
    plan_cmd_share = plan_allowed_cmds / plan_total_cmds if plan_total_cmds > 0 else None
    present_plans = [pm for pm in plan_entries if pm.plan_present]
    plan_mean_steps = (
        round(sum(pm.steps_count for pm in present_plans) / len(present_plans), 2)
        if present_plans
        else None
    )
    plan_mean_files = (
        round(sum(pm.files_to_change_count for pm in present_plans) / len(present_plans), 2)
        if present_plans
        else None
    )
    plan_total_calls = sum(pm.plan_llm_calls for pm in plan_entries)
    plan_total_tokens = sum(pm.plan_tokens for pm in plan_entries)

    code_entries = [
        e.code_metrics
        for e in deduped
        if e.status != "quota_exhausted" and e.code_metrics is not None
    ]
    code_applicable = len(code_entries)
    code_approved_count = sum(1 for cm in code_entries if cm.plan_approved)
    code_first_try = sum(1 for cm in code_entries if cm.edits_applied_first_try)
    code_after_retry = sum(1 for cm in code_entries if cm.edits_applied_after_retry)
    code_applied_total = sum(1 for cm in code_entries if cm.edits_applied)
    code_scope_violations = sum(1 for cm in code_entries if cm.scope_violation)
    code_recall_entries = [
        cm for cm in code_entries if cm.plan_approved and cm.diff_expected_file_recall is not None
    ]
    code_hits_total = sum(cm.expected_files_hits for cm in code_recall_entries)
    code_exp_total = sum(cm.expected_files_total for cm in code_recall_entries)
    code_recall_micro = code_hits_total / code_exp_total if code_exp_total > 0 else None
    code_recall_macro = (
        sum(
            float(cm.diff_expected_file_recall)
            for cm in code_recall_entries
            if cm.diff_expected_file_recall is not None
        )
        / len(code_recall_entries)
        if code_recall_entries
        else None
    )
    code_diff_files = sum(cm.diff_files_changed for cm in code_entries)
    code_added = sum(cm.diff_lines_added for cm in code_entries)
    code_removed = sum(cm.diff_lines_removed for cm in code_entries)
    code_checks_exec = sum(1 for cm in code_entries if cm.static_checks_executed)
    code_checks_pass = sum(
        1 for cm in code_entries if cm.static_checks_executed and cm.static_checks_passed
    )
    code_calls = sum(cm.coding_llm_calls for cm in code_entries)
    code_tokens = sum(cm.coding_tokens for cm in code_entries)
    code_dur_total = sum(cm.sandbox_duration_ms for cm in code_entries)
    code_dur_mean = round(code_dur_total / code_applicable, 2) if code_applicable > 0 else None

    verify_entries = [e.verify_metrics for e in deduped if e.verify_metrics is not None]
    verify_applicable = len(verify_entries)
    verify_completed_entries = [vm for vm in verify_entries if vm.verification_outcome is not None]
    verify_ready_count = sum(
        1 for vm in verify_completed_entries if vm.verification_outcome == "ready_for_review"
    )
    verify_needs_count = sum(
        1 for vm in verify_completed_entries if vm.verification_outcome == "needs_human_review"
    )
    verify_reason_counts: dict[str, int] = {}
    verify_classification_counts: dict[str, int] = {}
    for vm in verify_completed_entries:
        for reason in vm.verification_reasons:
            verify_reason_counts[reason] = verify_reason_counts.get(reason, 0) + 1
        for cls_name, cnt in vm.classification_counts.items():
            verify_classification_counts[cls_name] = (
                verify_classification_counts.get(cls_name, 0) + cnt
            )
    verify_relevant_passed = sum(
        1 for vm in verify_completed_entries if vm.relevant_tests_passed_after_coding
    )
    verify_repair_attempted = sum(
        1 for vm in verify_completed_entries if vm.repair_attempts_used > 0
    )
    verify_repair_attempts_total = sum(vm.repair_attempts_used for vm in verify_completed_entries)
    verify_repair_succeeded = sum(1 for vm in verify_completed_entries if vm.repair_succeeded)
    verify_scope_stopped = sum(1 for vm in verify_completed_entries if vm.scope_stopped)
    verify_review_incomplete = sum(1 for vm in verify_completed_entries if vm.review_incomplete)
    verify_calls = sum(vm.verify_llm_calls for vm in verify_entries)
    verify_tokens = sum(vm.verify_tokens for vm in verify_entries)
    verify_dur_total = sum(vm.sandbox_duration_ms for vm in verify_entries)
    verify_dur_mean = (
        round(verify_dur_total / verify_applicable, 2) if verify_applicable > 0 else None
    )

    e2e_entries = [e.e2e_metrics for e in deduped if e.e2e_metrics is not None]
    e2e_applicable = len(e2e_entries)
    e2e_preview_built = sum(1 for em in e2e_entries if em.pr_preview_built)
    e2e_claims_passed = sum(1 for em in e2e_entries if em.verify_pr_claims_passed)
    e2e_all_sections = sum(
        1 for em in e2e_entries if len(em.body_sections_present) == len(_REQUIRED_PR_BODY_SECTIONS)
    )
    e2e_clean_sanitization = sum(
        1 for em in e2e_entries if em.pr_preview_built and not em.sanitization_findings
    )
    e2e_pr_created = sum(1 for em in e2e_entries if em.pr_created)
    e2e_total_tokens = sum(em.total_tokens for em in e2e_entries)
    e2e_total_calls = sum(em.total_llm_calls for em in e2e_entries)
    e2e_mean_duration = (
        round(sum(em.duration_ms for em in e2e_entries) / e2e_applicable, 2)
        if e2e_applicable > 0
        else None
    )

    return ModelAggregateMetrics(
        model=model,
        dataset=dataset.dataset,
        prompt_versions=sorted({e.prompt_version for e in deduped}),
        commit_shas=sorted({e.commit_sha for e in deduped}),
        dataset_total_cases=len(dataset.cases),
        total_cases_recorded=len(deduped),
        completed_cases=len(completed),
        failed_cases=len(failed),
        quota_exhausted_cases=len(quota_stopped),
        outcome_matches=outcome_matches,
        outcome_denominator=outcome_den,
        recall_applicable_cases=len(recall_cases),
        recall_macro=recall_macro,
        relevant_file_hits_total=hits_for_recall,
        relevant_file_expected_total=expected_total,
        recall_micro=recall_micro,
        precision_applicable_cases=len(precision_cases),
        precision_macro=precision_macro,
        relevant_file_predicted_total=predicted_total,
        precision_micro=precision_micro,
        verified_evidence_total=verified_total,
        total_evidence_total=evidence_total,
        evidence_verification_rate=evidence_rate,
        total_llm_calls=total_calls,
        total_tokens=total_tokens,
        mean_latency_ms=mean_latency,
        plan_applicable_cases=plan_applicable,
        plan_valid_first_attempt_count=plan_valid_first,
        plan_valid_after_repair_count=plan_valid_after,
        plan_expected_files_hits_total=plan_hits_total,
        plan_expected_files_total=plan_exp_total,
        plan_files_recall_applicable_cases=len(plan_recall_entries),
        plan_files_recall_micro=plan_recall_micro,
        plan_files_recall_macro=plan_recall_macro,
        plan_allowed_commands_total=plan_allowed_cmds,
        plan_total_commands_total=plan_total_cmds,
        plan_allowed_commands_share=plan_cmd_share,
        plan_mean_steps=plan_mean_steps,
        plan_mean_files=plan_mean_files,
        plan_total_llm_calls=plan_total_calls,
        plan_total_tokens=plan_total_tokens,
        code_applicable_cases=code_applicable,
        code_approved_plan_cases=code_approved_count,
        code_edits_applied_first_try_count=code_first_try,
        code_edits_applied_after_retry_count=code_after_retry,
        code_edits_applied_total_count=code_applied_total,
        code_scope_violation_count=code_scope_violations,
        code_expected_files_hits_total=code_hits_total,
        code_expected_files_total=code_exp_total,
        code_diff_recall_applicable_cases=len(code_recall_entries),
        code_diff_recall_micro=code_recall_micro,
        code_diff_recall_macro=code_recall_macro,
        code_total_diff_files=code_diff_files,
        code_total_lines_added=code_added,
        code_total_lines_removed=code_removed,
        code_static_checks_executed_count=code_checks_exec,
        code_static_checks_passed_count=code_checks_pass,
        code_total_llm_calls=code_calls,
        code_total_tokens=code_tokens,
        code_total_sandbox_duration_ms=code_dur_total,
        code_mean_sandbox_duration_ms=code_dur_mean,
        verify_applicable_cases=verify_applicable,
        verify_completed_cases=len(verify_completed_entries),
        verify_ready_for_review_count=verify_ready_count,
        verify_needs_human_review_count=verify_needs_count,
        verify_reason_counts=verify_reason_counts,
        verify_relevant_tests_passed_count=verify_relevant_passed,
        verify_repair_attempted_cases=verify_repair_attempted,
        verify_repair_attempts_total=verify_repair_attempts_total,
        verify_repair_succeeded_count=verify_repair_succeeded,
        verify_scope_stop_count=verify_scope_stopped,
        verify_classification_counts=verify_classification_counts,
        verify_review_incomplete_count=verify_review_incomplete,
        verify_total_llm_calls=verify_calls,
        verify_total_tokens=verify_tokens,
        verify_total_sandbox_duration_ms=verify_dur_total,
        verify_mean_sandbox_duration_ms=verify_dur_mean,
        e2e_applicable_cases=e2e_applicable,
        e2e_pr_preview_built_count=e2e_preview_built,
        e2e_verify_pr_claims_passed_count=e2e_claims_passed,
        e2e_all_sections_present_count=e2e_all_sections,
        e2e_clean_sanitization_count=e2e_clean_sanitization,
        e2e_pr_created_count=e2e_pr_created,
        e2e_total_tokens=e2e_total_tokens,
        e2e_total_llm_calls=e2e_total_calls,
        e2e_mean_duration_ms=e2e_mean_duration,
    )


def _fmt_ratio(num: int, den: int) -> str:
    if den <= 0:
        return f"N/A ({num}/{den})"
    return f"{(num / den) * 100:.1f}% ({num}/{den})"


def _fmt_macro(val: float | None, count: int) -> str:
    if val is None or count <= 0:
        return f"N/A (0/{count})"
    return f"{val * 100:.1f}% (n={count})"


def render_markdown_summary(dataset: EvalDataset, store: EvalStore) -> str:
    """Render side-by-side Markdown evaluation summary with explicit denominators."""
    by_model: dict[str, list[CaseMetrics]] = {}
    for entry in store.results.values():
        by_model.setdefault(entry.model, []).append(entry)

    models = sorted(by_model.keys())
    aggregates = {
        model: aggregate_model_metrics(dataset, by_model[model], model=model) for model in models
    }

    lines: list[str] = [
        f"# Investigation Evaluation Summary — `{dataset.dataset}`",
        "",
        f"- **Dataset:** `{dataset.dataset}` ({len(dataset.cases)} curated cases)",
        f"- **Updated at:** `{store.updated_at}`",
        "- **Reporting policy:** Every metric is reported separately with its explicit "
        "numerator/denominator; no single combined score is computed.",
        "",
    ]

    if not models:
        lines.append("_No evaluation results recorded yet._")
        lines.append("")
        return "\n".join(lines)

    lines.append("## Side-by-Side Model Comparison")
    lines.append("")
    header = "| Metric | " + " | ".join(f"`{m}`" for m in models) + " |"
    separator = "| --- | " + " | ".join("---:" for _ in models) + " |"
    lines.extend([header, separator])

    def _row(label: str, values: list[str]) -> str:
        return "| " + label + " | " + " | ".join(values) + " |"

    lines.append(
        _row(
            "Cases completed / dataset",
            [
                f"{aggregates[m].completed_cases}/{aggregates[m].dataset_total_cases}"
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Failed / quota-stopped cases",
            [
                f"{aggregates[m].failed_cases} failed, {aggregates[m].quota_exhausted_cases} quota"
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Outcome match",
            [
                _fmt_ratio(aggregates[m].outcome_matches, aggregates[m].outcome_denominator)
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Relevant-file recall (micro)",
            [
                _fmt_ratio(
                    aggregates[m].relevant_file_hits_total,
                    aggregates[m].relevant_file_expected_total,
                )
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Relevant-file recall (macro, expected > 0)",
            [
                _fmt_macro(aggregates[m].recall_macro, aggregates[m].recall_applicable_cases)
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Relevant-file precision (micro)",
            [
                _fmt_ratio(
                    aggregates[m].relevant_file_hits_total,
                    aggregates[m].relevant_file_predicted_total,
                )
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Relevant-file precision (macro, predicted > 0)",
            [
                _fmt_macro(
                    aggregates[m].precision_macro,
                    aggregates[m].precision_applicable_cases,
                )
                for m in models
            ],
        )
    )
    lines.append(
        _row(
            "Evidence verification rate",
            [
                _fmt_ratio(
                    aggregates[m].verified_evidence_total,
                    aggregates[m].total_evidence_total,
                )
                for m in models
            ],
        )
    )
    lines.append(_row("Total LLM calls", [str(aggregates[m].total_llm_calls) for m in models]))
    lines.append(_row("Total tokens", [str(aggregates[m].total_tokens) for m in models]))
    lines.append(
        _row(
            "Mean case latency (ms)",
            [
                (
                    f"{aggregates[m].mean_latency_ms:.1f} ms (n={aggregates[m].completed_cases})"
                    if aggregates[m].mean_latency_ms is not None
                    else "N/A (n=0)"
                )
                for m in models
            ],
        )
    )
    lines.append("")

    if any(aggregates[m].plan_applicable_cases > 0 for m in models):
        lines.append(f"## Plan Evaluation (`--stage plan`) — `{dataset.dataset}`")
        lines.append("")
        lines.extend([header, separator])
        lines.append(
            _row(
                "Plan cases evaluated (`expected_outcome=investigated`)",
                [
                    f"{aggregates[m].plan_applicable_cases}/{aggregates[m].dataset_total_cases}"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Validation pass rate (first attempt)",
                [
                    _fmt_ratio(
                        aggregates[m].plan_valid_first_attempt_count,
                        aggregates[m].plan_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Validation pass rate (after repair)",
                [
                    _fmt_ratio(
                        aggregates[m].plan_valid_after_repair_count,
                        aggregates[m].plan_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Expected files recall in `files_to_change` (micro)",
                [
                    _fmt_ratio(
                        aggregates[m].plan_expected_files_hits_total,
                        aggregates[m].plan_expected_files_total,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Expected files recall in `files_to_change` (macro)",
                [
                    _fmt_macro(
                        aggregates[m].plan_files_recall_macro,
                        aggregates[m].plan_files_recall_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Allowlisted `test_commands` share",
                [
                    _fmt_ratio(
                        aggregates[m].plan_allowed_commands_total,
                        aggregates[m].plan_total_commands_total,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Mean plan size (steps / files)",
                [
                    (
                        f"{aggregates[m].plan_mean_steps:.1f} steps / "
                        f"{aggregates[m].plan_mean_files:.1f} files "
                        f"(n={aggregates[m].plan_applicable_cases})"
                        if aggregates[m].plan_mean_steps is not None
                        and aggregates[m].plan_mean_files is not None
                        else "N/A (n=0)"
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Plan LLM calls",
                [
                    f"{aggregates[m].plan_total_llm_calls} "
                    f"(n={aggregates[m].plan_applicable_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Plan tokens",
                [
                    f"{aggregates[m].plan_total_tokens} (n={aggregates[m].plan_applicable_cases})"
                    for m in models
                ],
            )
        )
        lines.append("")

    if any(aggregates[m].code_applicable_cases > 0 for m in models):
        lines.append(f"## Code Evaluation (`--stage code`) — `{dataset.dataset}`")
        lines.append("")
        lines.extend([header, separator])
        lines.append(
            _row(
                "Code cases evaluated (`expected_outcome=investigated`)",
                [
                    f"{aggregates[m].code_applicable_cases}/{aggregates[m].dataset_total_cases}"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Approved plans (eval harness)",
                [
                    _fmt_ratio(
                        aggregates[m].code_approved_plan_cases,
                        aggregates[m].code_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Edits applied (first try)",
                [
                    _fmt_ratio(
                        aggregates[m].code_edits_applied_first_try_count,
                        aggregates[m].code_approved_plan_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Edits applied (after 1 retry)",
                [
                    _fmt_ratio(
                        aggregates[m].code_edits_applied_after_retry_count,
                        aggregates[m].code_approved_plan_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Edits applied (total)",
                [
                    _fmt_ratio(
                        aggregates[m].code_edits_applied_total_count,
                        aggregates[m].code_approved_plan_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Scope violations",
                [
                    _fmt_ratio(
                        aggregates[m].code_scope_violation_count,
                        aggregates[m].code_approved_plan_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Expected files recall in diff (micro)",
                [
                    _fmt_ratio(
                        aggregates[m].code_expected_files_hits_total,
                        aggregates[m].code_expected_files_total,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Expected files recall in diff (macro)",
                [
                    _fmt_macro(
                        aggregates[m].code_diff_recall_macro,
                        aggregates[m].code_diff_recall_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Diff size (files / +lines / -lines)",
                [
                    f"{aggregates[m].code_total_diff_files} files "
                    f"(+{aggregates[m].code_total_lines_added} / "
                    f"-{aggregates[m].code_total_lines_removed}, "
                    f"n={aggregates[m].code_approved_plan_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Static check pass rate",
                [
                    _fmt_ratio(
                        aggregates[m].code_static_checks_passed_count,
                        aggregates[m].code_static_checks_executed_count,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Coding LLM calls",
                [
                    f"{aggregates[m].code_total_llm_calls} "
                    f"(n={aggregates[m].code_approved_plan_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Coding tokens",
                [
                    f"{aggregates[m].code_total_tokens} "
                    f"(n={aggregates[m].code_approved_plan_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Mean sandbox duration (ms)",
                [
                    (
                        f"{aggregates[m].code_mean_sandbox_duration_ms:.1f} ms "
                        f"(n={aggregates[m].code_applicable_cases})"
                        if aggregates[m].code_mean_sandbox_duration_ms is not None
                        else "N/A (n=0)"
                    )
                    for m in models
                ],
            )
        )
        lines.append("")

    if any(aggregates[m].verify_applicable_cases > 0 for m in models):
        lines.append("## Verification Stage Metrics (Phase 6)")
        lines.append("")
        lines.append(
            "> **Important:** Verification evaluation measures whether the system's own checks "
            "pass (relevant/broad pytest runs, bounded repair loop, and diff review), **NOT** "
            "whether a fix is truly correct, because the sample repository's visible tests are "
            "the only oracle."
        )
        lines.append("")
        lines.extend([header, separator])
        lines.append(
            _row(
                "Verification cases evaluated (`expected_outcome=investigated`)",
                [
                    f"{aggregates[m].verify_applicable_cases}/{aggregates[m].dataset_total_cases}"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Ready for human review",
                [
                    _fmt_ratio(
                        aggregates[m].verify_ready_for_review_count,
                        aggregates[m].verify_completed_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Needs human review",
                [
                    _fmt_ratio(
                        aggregates[m].verify_needs_human_review_count,
                        aggregates[m].verify_completed_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Needs-review reasons",
                [
                    (
                        ", ".join(
                            f"`{k}`={v}"
                            for k, v in sorted(aggregates[m].verify_reason_counts.items())
                        )
                        if aggregates[m].verify_reason_counts
                        else "none"
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Relevant tests pass after coding",
                [
                    _fmt_ratio(
                        aggregates[m].verify_relevant_tests_passed_count,
                        aggregates[m].verify_completed_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Repair attempts used (total / cases)",
                [
                    f"{aggregates[m].verify_repair_attempts_total} "
                    f"({aggregates[m].verify_repair_attempted_cases}/"
                    f"{aggregates[m].verify_completed_cases} cases)"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Repair success rate",
                [
                    _fmt_ratio(
                        aggregates[m].verify_repair_succeeded_count,
                        aggregates[m].verify_repair_attempted_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Scope-stop count",
                [
                    _fmt_ratio(
                        aggregates[m].verify_scope_stop_count,
                        aggregates[m].verify_completed_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Review incomplete rate",
                [
                    _fmt_ratio(
                        aggregates[m].verify_review_incomplete_count,
                        aggregates[m].verify_completed_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Test classifications",
                [
                    (
                        ", ".join(
                            f"`{k}`={v}"
                            for k, v in sorted(aggregates[m].verify_classification_counts.items())
                        )
                        if aggregates[m].verify_classification_counts
                        else "none"
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Verify LLM calls (repair+review)",
                [
                    f"{aggregates[m].verify_total_llm_calls} "
                    f"(n={aggregates[m].verify_applicable_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Verify tokens (repair+review)",
                [
                    f"{aggregates[m].verify_total_tokens} "
                    f"(n={aggregates[m].verify_applicable_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Verify mean sandbox duration (ms)",
                [
                    (
                        f"{aggregates[m].verify_mean_sandbox_duration_ms:.1f} ms "
                        f"(n={aggregates[m].verify_applicable_cases})"
                        if aggregates[m].verify_mean_sandbox_duration_ms is not None
                        else "N/A (n=0)"
                    )
                    for m in models
                ],
            )
        )
        lines.append("")

    if any(aggregates[m].e2e_applicable_cases > 0 for m in models):
        lines.append(f"## End-to-End Stage Metrics (Phase 7) — `{dataset.dataset}`")
        lines.append("")
        lines.extend([header, separator])
        lines.append(
            _row(
                "E2E cases evaluated",
                [
                    f"{aggregates[m].e2e_applicable_cases}/{aggregates[m].dataset_total_cases}"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "PR preview built",
                [
                    _fmt_ratio(
                        aggregates[m].e2e_pr_preview_built_count,
                        aggregates[m].e2e_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "verify_pr_claims passed",
                [
                    _fmt_ratio(
                        aggregates[m].e2e_verify_pr_claims_passed_count,
                        aggregates[m].e2e_pr_preview_built_count,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "All 5 PR body sections present",
                [
                    _fmt_ratio(
                        aggregates[m].e2e_all_sections_present_count,
                        aggregates[m].e2e_pr_preview_built_count,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Clean sanitization (0 findings)",
                [
                    _fmt_ratio(
                        aggregates[m].e2e_clean_sanitization_count,
                        aggregates[m].e2e_pr_preview_built_count,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "Draft PR created",
                [
                    _fmt_ratio(
                        aggregates[m].e2e_pr_created_count,
                        aggregates[m].e2e_applicable_cases,
                    )
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "E2E total tokens / calls",
                [
                    f"{aggregates[m].e2e_total_tokens} tokens / "
                    f"{aggregates[m].e2e_total_llm_calls} calls "
                    f"(n={aggregates[m].e2e_applicable_cases})"
                    for m in models
                ],
            )
        )
        lines.append(
            _row(
                "E2E mean duration (ms)",
                [
                    (
                        f"{aggregates[m].e2e_mean_duration_ms:.1f} ms "
                        f"(n={aggregates[m].e2e_applicable_cases})"
                        if aggregates[m].e2e_mean_duration_ms is not None
                        else "N/A (n=0)"
                    )
                    for m in models
                ],
            )
        )
        lines.append("")

        for model in models:
            entries = [
                e for e in _latest_entries_by_case(by_model[model]) if e.e2e_metrics is not None
            ]
            if not entries:
                continue
            lines.append(f"### E2E Per-Case Details — `{model}` (`{dataset.dataset}`)")
            lines.append("")
            lines.append(
                "| Case | Outcome | Preview | verify_pr_claims | Sections | Sanitization | "
                "PR | Tokens | Calls | Duration (ms) |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |")
            for entry in entries:
                em = entry.e2e_metrics
                if em is None:
                    continue
                sec_str = f"{len(em.body_sections_present)}/{len(_REQUIRED_PR_BODY_SECTIONS)}"
                san_str = (
                    "clean" if not em.sanitization_findings else ", ".join(em.sanitization_findings)
                )
                pr_str = f"#{em.pr_number}" if em.pr_number is not None else "stopped_at_gate"
                lines.append(
                    f"| `{entry.case_id}` | `{em.outcome or 'none'}` | "
                    f"{'yes' if em.pr_preview_built else 'no'} | "
                    f"{'pass' if em.verify_pr_claims_passed else 'fail'} | "
                    f"{sec_str} | {san_str} | {pr_str} | "
                    f"{em.total_tokens} | {em.total_llm_calls} | {em.duration_ms:.1f} |"
                )
            lines.append("")

    for model in models:
        agg = aggregates[model]
        entries = _latest_entries_by_case(by_model[model])
        lines.append(f"## Per-Case Details — `{model}`")
        lines.append("")
        lines.append(
            f"Prompt versions: `{', '.join(agg.prompt_versions)}` | "
            f"Commits: `{', '.join(sha[:10] for sha in agg.commit_shas)}`"
        )
        lines.append("")
        lines.append(
            "| Case | Issue | Status | Outcome (exp -> got) | Match | Recall | Precision | "
            "Verified evidence | LLM calls | Tokens | Latency (ms) |"
        )
        lines.append("| --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for entry in entries:
            outcome_col = (
                f"`{entry.expected_outcome}` -> `{entry.actual_outcome}`"
                if entry.actual_outcome
                else f"`{entry.expected_outcome}` -> `{entry.failure_reason or entry.status}`"
            )
            match_col = (
                "yes"
                if entry.outcome_match is True
                else ("no" if entry.outcome_match is False else "N/A")
            )
            recall_col = (
                _fmt_ratio(entry.relevant_file_hits, len(entry.expected_files))
                if entry.expected_files
                else "N/A (0 expected)"
            )
            prec_col = (
                _fmt_ratio(entry.relevant_file_hits, len(entry.predicted_files))
                if entry.predicted_files
                else "N/A (0 predicted)"
            )
            ev_col = (
                _fmt_ratio(entry.verified_evidence, entry.total_evidence)
                if entry.total_evidence > 0
                else "N/A (0/0)"
            )
            lines.append(
                f"| `{entry.case_id}` | #{entry.issue_number} | `{entry.status}` | "
                f"{outcome_col} | {match_col} | {recall_col} | {prec_col} | {ev_col} | "
                f"{entry.llm_calls} | {entry.tokens} | {entry.latency_ms:.1f} |"
            )
        lines.append("")

    return "\n".join(lines)


async def resolve_remote_head_sha(
    github_client: GitHubClient,
    *,
    installation_id: int,
    owner: str,
    name: str,
) -> str:
    """Resolve current remote HEAD commit SHA using token-isolated GIT_ASKPASS."""
    token = await github_client.get_installation_token(installation_id)
    env = build_git_env(token)
    remote_url = f"https://github.com/{owner}/{name}.git"

    def _run_ls_remote() -> str:
        proc = subprocess.run(
            ["git", "ls-remote", remote_url, "HEAD"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            raise EvalConfigurationError(
                f"Failed to resolve remote HEAD SHA for {owner}/{name} (exit {proc.returncode})"
            )
        line = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
        sha = line.split()[0] if line else ""
        if len(sha) < 7:
            raise EvalConfigurationError(f"Unexpected git ls-remote output for {owner}/{name}")
        return sha

    return await asyncio.to_thread(_run_ls_remote)


def _quota_kind_from_reason(
    failure_reason: str | None,
    payload: dict[str, Any] | None = None,
) -> QuotaLimitKind | None:
    if failure_reason == "RATE_LIMIT_TPD_EXHAUSTED":
        return "tpd_exhausted"
    if failure_reason == "RATE_LIMIT_RPD_EXHAUSTED":
        return "rpd_exhausted"
    if payload:
        limit_kind = payload.get("limit_kind")
        if limit_kind == "tpd_exhausted":
            return "tpd_exhausted"
        if limit_kind == "rpd_exhausted":
            return "rpd_exhausted"
    return None


async def execute_evaluation(
    *,
    dataset: EvalDataset,
    model: str,
    prompt_version: str,
    commit_sha: str,
    output_dir: Path,
    case_executor: CaseExecutor,
    case_ids: Sequence[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    pace_seconds: float = 0.0,
    stage: EvalStage = "investigation",
) -> EvalRunSummary:
    """Execute evaluation loop with caching, quota-exhaustion stop, and reporting."""
    selected = select_cases(dataset, case_ids=case_ids, limit=limit)
    results_path = output_dir / "results.json"
    summary_path = output_dir / "summary.md"
    store = load_eval_store(results_path, dataset_name=dataset.dataset)

    planned: list[PlannedCaseAction] = []
    for case in selected:
        key = make_cache_key(case.id, commit_sha, prompt_version, model)
        existing = store.results.get(key)
        action: Literal["skip_cached", "run"] = (
            "skip_cached" if existing is not None and existing.status == "completed" else "run"
        )
        planned.append(
            PlannedCaseAction(
                case_id=case.id,
                issue_number=case.issue_number,
                cache_key=key,
                action=action,
                commit_sha=commit_sha,
                prompt_version=prompt_version,
                model=model,
            )
        )

    skipped_count = sum(1 for item in planned if item.action == "skip_cached")
    if dry_run:
        return EvalRunSummary(
            dataset=dataset.dataset,
            model=model,
            commit_sha=commit_sha,
            prompt_version=prompt_version,
            dry_run=True,
            planned=planned,
            ran_cases=0,
            skipped_cached=skipped_count,
            stopped_due_to_quota=False,
            results_path=None,
            summary_path=None,
        )

    ran_cases = 0
    stopped_due_to_quota = False
    quota_limit_kind: QuotaLimitKind | None = None

    to_run = [
        (case, plan) for case, plan in zip(selected, planned, strict=True) if plan.action == "run"
    ]

    for idx, (case, _plan) in enumerate(to_run):
        if idx > 0 and pace_seconds > 0:
            await asyncio.sleep(pace_seconds)

        ran_cases += 1
        outcome = await case_executor(case, commit_sha, model)
        effective_sha = outcome.commit_sha or commit_sha
        cache_key = make_cache_key(case.id, effective_sha, prompt_version, model)

        if outcome.status == "completed" and outcome.report is not None:
            plan_metrics = (
                score_case_plan(
                    case,
                    outcome.plan_metadata,
                    plan_llm_calls=outcome.plan_llm_calls,
                    plan_tokens=outcome.plan_tokens,
                )
                if stage in {"plan", "code", "verify"} and case.expected_outcome == "investigated"
                else None
            )
            code_metrics = (
                score_case_code(
                    case,
                    plan_approved=outcome.plan_approved,
                    code_edits=outcome.code_edits_metadata,
                    code_diff=outcome.code_diff_metadata,
                    static_checks=outcome.static_check_report,
                    retry_count=outcome.code_retry_count,
                    coding_llm_calls=outcome.code_llm_calls,
                    coding_tokens=outcome.code_tokens,
                    sandbox_duration_ms=outcome.sandbox_duration_ms,
                    coding_failure_reason=outcome.coding_failure_reason,
                )
                if stage in {"code", "verify", "e2e"} and case.expected_outcome == "investigated"
                else None
            )
            verify_metrics = (
                score_case_verify(
                    verification_result=outcome.verification_result,
                    verify_llm_calls=outcome.verify_llm_calls,
                    verify_tokens=outcome.verify_tokens,
                    sandbox_duration_ms=outcome.sandbox_duration_ms,
                    verification_failure_reason=outcome.failure_reason,
                )
                if stage in {"verify", "e2e"} and case.expected_outcome == "investigated"
                else None
            )
            metrics = score_case_report(
                case,
                outcome.report,
                commit_sha=effective_sha,
                prompt_version=prompt_version,
                model=model,
                task_id=outcome.task_id,
                run_id=outcome.run_id,
                latency_ms=outcome.latency_ms,
                llm_calls=outcome.llm_calls,
                tokens=outcome.tokens,
                stage=stage,
                plan_metrics=plan_metrics,
                code_metrics=code_metrics,
                verify_metrics=verify_metrics,
                e2e_metrics=outcome.e2e_metrics,
            )
            store.results[cache_key] = metrics
        else:
            code_metrics_failed = (
                score_case_code(
                    case,
                    plan_approved=outcome.plan_approved,
                    code_edits=outcome.code_edits_metadata,
                    code_diff=outcome.code_diff_metadata,
                    static_checks=outcome.static_check_report,
                    retry_count=outcome.code_retry_count,
                    coding_llm_calls=outcome.code_llm_calls,
                    coding_tokens=outcome.code_tokens,
                    sandbox_duration_ms=outcome.sandbox_duration_ms,
                    coding_failure_reason=outcome.coding_failure_reason or outcome.failure_reason,
                )
                if (
                    stage in {"code", "verify", "e2e"}
                    and outcome.status == "failed"
                    and case.expected_outcome == "investigated"
                    and outcome.plan_approved
                )
                else None
            )
            verify_metrics_failed = (
                score_case_verify(
                    verification_result=outcome.verification_result,
                    verify_llm_calls=outcome.verify_llm_calls,
                    verify_tokens=outcome.verify_tokens,
                    sandbox_duration_ms=outcome.sandbox_duration_ms,
                    verification_failure_reason=outcome.failure_reason,
                )
                if (
                    stage in {"verify", "e2e"}
                    and outcome.status == "failed"
                    and case.expected_outcome == "investigated"
                    and outcome.plan_approved
                )
                else None
            )
            metrics = CaseMetrics(
                case_id=case.id,
                issue_number=case.issue_number,
                commit_sha=effective_sha,
                prompt_version=prompt_version,
                model=model,
                stage=stage,
                status=outcome.status,
                task_id=outcome.task_id,
                run_id=outcome.run_id,
                expected_outcome=case.expected_outcome,
                actual_outcome=None,
                outcome_match=None,
                expected_files=[normalize_repo_path(p) for p in case.expected_files],
                predicted_files=[],
                relevant_file_hits=0,
                relevant_file_recall=None,
                relevant_file_precision=None,
                verified_evidence=0,
                total_evidence=0,
                evidence_verification_rate=None,
                llm_calls=outcome.llm_calls,
                tokens=outcome.tokens,
                latency_ms=round(outcome.latency_ms, 2),
                failure_reason=outcome.failure_reason,
                code_metrics=code_metrics_failed,
                verify_metrics=verify_metrics_failed,
                recorded_at=datetime.now(UTC).isoformat(),
            )
            store.results[cache_key] = metrics

        save_eval_store(results_path, store)
        summary_path.write_text(render_markdown_summary(dataset, store), encoding="utf-8")

        if outcome.status == "quota_exhausted" or outcome.quota_limit_kind is not None:
            stopped_due_to_quota = True
            quota_limit_kind = outcome.quota_limit_kind or _quota_kind_from_reason(
                outcome.failure_reason
            )
            break

    if not to_run:
        save_eval_store(results_path, store)
        summary_path.write_text(render_markdown_summary(dataset, store), encoding="utf-8")

    return EvalRunSummary(
        dataset=dataset.dataset,
        model=model,
        commit_sha=commit_sha,
        prompt_version=prompt_version,
        dry_run=False,
        planned=planned,
        ran_cases=ran_cases,
        skipped_cached=skipped_count,
        stopped_due_to_quota=stopped_due_to_quota,
        quota_limit_kind=quota_limit_kind,
        results_path=results_path,
        summary_path=summary_path,
    )


async def approve_eval_plan_programmatically(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    allow_eval_plan_approval: bool,
) -> Approval | None:
    """Eval-only programmatic plan approval helper.

    SECURITY: Gated behind `--allow-eval-plan-approval` and restricted to
    `evaluation/investigation/run_eval.py`. Never callable from the product API or UI.
    """
    if not allow_eval_plan_approval:
        raise EvalConfigurationError(
            "Programmatic plan approval requires explicit --allow-eval-plan-approval flag"
        )
    async with session_factory() as session:
        approval = (
            await session.execute(
                select(Approval)
                .where(
                    Approval.run_id == run_id,
                    Approval.approval_type == "plan_approval",
                    Approval.status == "pending",
                )
                .order_by(Approval.created_at.desc(), Approval.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if approval is None:
            return None
        approval.decision = "approved"
        approval.status = "approved"
        approval.decided_by = reviewer_id
        approval.decided_at = datetime.now(UTC)
        approval.comment = "[eval-harness] programmatic approval under --allow-eval-plan-approval"
        session.add(
            AgentEvent(
                run_id=run_id,
                agent="evaluation",
                event_type="plan_decision_recorded",
                payload={
                    "approval_id": str(approval.id),
                    "decision": "approved",
                    "plan_version": approval.plan_version,
                    "plan_hash": approval.plan_hash,
                    "eval_harness": True,
                },
            )
        )
        await session.commit()
        return approval


async def approve_eval_final_review_programmatically(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    reviewer_id: uuid.UUID,
    allow_eval_final_approval: bool,
    create_pr: bool,
    github_write_enabled: bool,
    expected_repo_full_name: str,
    actual_repo_full_name: str,
) -> Approval | None:
    """Eval-only programmatic final-review approval.

    SECURITY: Gated behind `--allow-eval-final-approval`, `--create-pr`,
    `GITHUB_WRITE_ENABLED=true`, and exact `EVAL_REPO_FULL_NAME` match.
    Never callable from the product API or UI.
    """
    if not allow_eval_final_approval:
        raise EvalConfigurationError(
            "Programmatic final review approval requires explicit --allow-eval-final-approval flag"
        )
    if not create_pr or not github_write_enabled:
        raise EvalConfigurationError(
            "Creating real pull requests requires BOTH --create-pr AND GITHUB_WRITE_ENABLED=true"
        )
    if actual_repo_full_name != expected_repo_full_name:
        raise EvalConfigurationError(
            f"Refusing PR creation for {actual_repo_full_name!r}; "
            f"only EVAL_REPO_FULL_NAME={expected_repo_full_name!r} is permitted"
        )

    async with session_factory() as session:
        approval = (
            await session.execute(
                select(Approval)
                .where(
                    Approval.run_id == run_id,
                    Approval.approval_type == "final_review",
                    Approval.status == "pending",
                    Approval.decision.is_(None),
                )
                .order_by(Approval.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if approval is None:
            return None

        now = datetime.now(UTC)
        approval.status = "approved"
        approval.decision = "approved"
        approval.decided_by = reviewer_id
        approval.decided_at = now
        approval.comment = "[eval-harness] programmatic approval under --allow-eval-final-approval"
        session.add(
            AgentEvent(
                run_id=run_id,
                agent="evaluation",
                event_type="final_review_decision_recorded",
                payload={
                    "approval_id": str(approval.id),
                    "decision": "approved",
                    "diff_hash": approval.diff_hash,
                    "verification_result_hash": approval.verification_result_hash,
                    "base_sha": approval.base_sha,
                    "eval_harness": True,
                },
            )
        )
        await session.commit()
        return approval


async def _run_cli_live(args: argparse.Namespace) -> int:
    stage: EvalStage = args.stage
    allow_eval_plan_approval = bool(getattr(args, "allow_eval_plan_approval", False))
    create_pr = bool(getattr(args, "create_pr", False))
    allow_eval_final_approval = bool(getattr(args, "allow_eval_final_approval", False))
    if stage in {"code", "verify", "e2e"} and not args.dry_run and not allow_eval_plan_approval:
        raise EvalConfigurationError(
            f"--stage {stage} requires explicit --allow-eval-plan-approval "
            "(eval-only flag; never used by product UI)"
        )

    load_dotenv(_REPO_ROOT / ".env", override=False)
    owner, repo_name = parse_repo_full_name(os.environ.get("EVAL_REPO_FULL_NAME"))
    dataset = load_dataset(Path(args.dataset))
    settings: WorkerSettings = load_worker_settings()
    if stage == "e2e" and create_pr and not args.dry_run:
        if not settings.GITHUB_WRITE_ENABLED:
            raise EvalConfigurationError(
                "Creating real pull requests requires BOTH --create-pr AND "
                "GITHUB_WRITE_ENABLED=true"
            )
        if not allow_eval_final_approval:
            raise EvalConfigurationError(
                "--create-pr requires explicit --allow-eval-final-approval "
                "(eval-only flag; never used by product UI)"
            )
    output_dir = Path(args.output_dir)
    case_ids = args.cases.split(",") if args.cases else None

    if stage == "investigation":
        prompt_version = PROMPT_VERSION
    elif stage == "plan":
        prompt_version = f"{PROMPT_VERSION}+{PLANNING_PROMPT_VERSION}"
    elif stage == "code":
        prompt_version = f"{PROMPT_VERSION}+{PLANNING_PROMPT_VERSION}+{CODING_PROMPT_VERSION}"
    else:
        prompt_version = (
            f"{PROMPT_VERSION}+{PLANNING_PROMPT_VERSION}+{CODING_PROMPT_VERSION}"
            f"+{REPAIR_PROMPT_VERSION}+{REVIEW_PROMPT_VERSION}"
        )

    if args.dry_run:
        sha = args.commit_sha or "dry-run-head"
        summary = await execute_evaluation(
            dataset=dataset,
            model=settings.LLM_PRIMARY_MODEL,
            prompt_version=prompt_version,
            commit_sha=sha,
            output_dir=output_dir,
            case_executor=_unused_dry_run_executor,
            case_ids=case_ids,
            limit=args.limit,
            dry_run=True,
            pace_seconds=args.pace_seconds,
            stage=stage,
        )
        print(
            f"[DRY RUN] dataset={summary.dataset} repo={owner}/{repo_name} "
            f"model={summary.model} prompt={summary.prompt_version} "
            f"max_request_tokens={settings.LLM_MAX_REQUEST_TOKENS}"
        )
        for item in summary.planned:
            print(
                f"  - {item.case_id} (#{item.issue_number}): {item.action} [key={item.cache_key}]"
            )
        return 0

    if settings.GITHUB_APP_ID is None or settings.GITHUB_APP_PRIVATE_KEY_PATH is None:
        raise EvalConfigurationError(
            "GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_PATH must be configured for live evaluation"
        )

    engine = create_async_engine(str(settings.DATABASE_URL), future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    redis_client = Redis.from_url(str(settings.REDIS_URL), decode_responses=True)
    github_client = GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            api_base_url=settings.GITHUB_API_BASE_URL,
        )
    )
    router = create_router(
        settings,
        daily_quota_store=RedisDailyQuotaStore(redis_client),
    )

    try:
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Repository, GitHubInstallation)
                    .join(
                        GitHubInstallation,
                        Repository.installation_id == GitHubInstallation.id,
                    )
                    .where(
                        Repository.owner == owner,
                        Repository.name == repo_name,
                        Repository.is_active.is_(True),
                    )
                )
            ).first()
            if row is None:
                raise EvalConfigurationError(
                    f"Active synced repository {owner}/{repo_name!r} not found in database"
                )
            repository, installation = row[0], row[1]

            user = (
                await session.execute(select(User).order_by(User.created_at.asc()).limit(1))
            ).scalar_one_or_none()
            if user is None:
                raise EvalConfigurationError(
                    "No user found in database; run seed_dev_data before live evaluation"
                )

        commit_sha = args.commit_sha or await resolve_remote_head_sha(
            github_client,
            installation_id=installation.installation_id,
            owner=owner,
            name=repo_name,
        )

        async def _execute_live_case(
            case: EvalCase,
            target_sha: str,
            model_name: str,
        ) -> PipelineCaseOutcome:
            started = time.perf_counter()
            issue = await github_client.get_issue(
                installation.installation_id,
                owner,
                repo_name,
                case.issue_number,
            )
            max_comments = int(os.environ.get("ISSUE_MAX_COMMENTS", "50"))
            max_body_chars = int(os.environ.get("ISSUE_MAX_BODY_CHARS", "16000"))
            comments = await github_client.list_issue_comments(
                installation.installation_id,
                owner,
                repo_name,
                case.issue_number,
                max_comments=max_comments,
            )
            snapshot = build_issue_snapshot(
                issue,
                comments,
                max_comments=max_comments,
                max_body_chars=max_body_chars,
            )

            task_id = uuid.uuid4()
            run_id = uuid.uuid4()
            idem_key = f"eval:{stage}:{case.id}:{target_sha}:{prompt_version}:{model_name}:{run_id}"

            async with session_factory() as session:
                task = Task(
                    id=task_id,
                    repository_id=repository.id,
                    issue_number=case.issue_number,
                    issue_title=issue.title[:512] if issue.title else None,
                    issue_url=issue.html_url,
                    status=TaskStatus.QUEUED,
                    current_stage="queued",
                    created_by=user.id,
                    idempotency_key=idem_key,
                )
                run = TaskRun(
                    id=run_id,
                    task_id=task_id,
                    status=TaskStatus.QUEUED,
                )
                snapshot_artifact = Artifact(
                    run_id=run_id,
                    artifact_type="issue_snapshot",
                    storage_key=f"db://artifacts/{run_id}/issue_snapshot.json",
                    artifact_metadata=snapshot,
                )
                session.add_all(
                    [
                        task,
                        run,
                        snapshot_artifact,
                        AgentEvent(
                            run_id=run_id,
                            agent="evaluation",
                            event_type="task_created",
                            payload={"case_id": case.id, "issue_number": case.issue_number},
                        ),
                    ]
                )
                await session.commit()

            run_plan_stage = (
                stage in {"plan", "code", "verify", "e2e"}
                and case.expected_outcome == "investigated"
            )
            run_code_stage = (
                stage in {"code", "verify", "e2e"} and case.expected_outcome == "investigated"
            )
            run_e2e_stage = stage == "e2e" and case.expected_outcome == "investigated"
            plan_approved = False
            try:
                await run_investigation_async(
                    str(task_id),
                    str(run_id),
                    settings=settings,
                    session_factory=session_factory,
                    redis_client=redis_client,
                    github_client=github_client,
                    router=router,
                    stop_after_investigation=not run_plan_stage,
                )
                if run_code_stage:
                    eval_approval = await approve_eval_plan_programmatically(
                        session_factory,
                        run_id=run_id,
                        reviewer_id=user.id,
                        allow_eval_plan_approval=allow_eval_plan_approval,
                    )
                    if eval_approval is not None:
                        plan_approved = True
                        await run_resume_async(
                            str(run_id),
                            str(eval_approval.id),
                            settings=settings,
                            session_factory=session_factory,
                            redis_client=redis_client,
                            github_client=github_client,
                            router=router,
                            stop_after_coding=(stage == "code"),
                        )
                        if run_e2e_stage and create_pr:
                            final_approval = await approve_eval_final_review_programmatically(
                                session_factory,
                                run_id=run_id,
                                reviewer_id=user.id,
                                allow_eval_final_approval=allow_eval_final_approval,
                                create_pr=create_pr,
                                github_write_enabled=settings.GITHUB_WRITE_ENABLED,
                                expected_repo_full_name=f"{owner}/{repo_name}",
                                actual_repo_full_name=f"{repository.owner}/{repository.name}",
                            )
                            if final_approval is not None:
                                await run_resume_async(
                                    str(run_id),
                                    str(final_approval.id),
                                    settings=settings,
                                    session_factory=session_factory,
                                    redis_client=redis_client,
                                    github_client=github_client,
                                    router=router,
                                )
            except RateLimitExceededError as exc:
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                if exc.limit_kind in {"tpd_exhausted", "rpd_exhausted"}:
                    limit_kind: QuotaLimitKind = (
                        "tpd_exhausted" if exc.limit_kind == "tpd_exhausted" else "rpd_exhausted"
                    )
                    return PipelineCaseOutcome(
                        status="quota_exhausted",
                        task_id=str(task_id),
                        run_id=str(run_id),
                        commit_sha=target_sha,
                        latency_ms=elapsed_ms,
                        failure_reason=f"RATE_LIMIT_{exc.limit_kind.upper()}",
                        quota_limit_kind=limit_kind,
                    )
                return PipelineCaseOutcome(
                    status="failed",
                    task_id=str(task_id),
                    run_id=str(run_id),
                    commit_sha=target_sha,
                    latency_ms=elapsed_ms,
                    failure_reason=f"RATE_LIMIT_{exc.limit_kind.upper()}",
                )

            elapsed_ms = (time.perf_counter() - started) * 1000.0

            async with session_factory() as session:
                db_task = (
                    await session.execute(select(Task).where(Task.id == task_id))
                ).scalar_one()
                report_art = (
                    await session.execute(
                        select(Artifact)
                        .where(
                            Artifact.run_id == run_id,
                            Artifact.artifact_type == "investigation_report",
                        )
                        .order_by(Artifact.created_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                plan_art = (
                    (
                        await session.execute(
                            select(Artifact)
                            .where(
                                Artifact.run_id == run_id,
                                Artifact.artifact_type == "implementation_plan",
                            )
                            .order_by(Artifact.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if run_plan_stage
                    else None
                )
                edits_art = (
                    (
                        await session.execute(
                            select(Artifact)
                            .where(
                                Artifact.run_id == run_id,
                                Artifact.artifact_type == "code_edits",
                            )
                            .order_by(Artifact.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if run_code_stage
                    else None
                )
                diff_art = (
                    (
                        await session.execute(
                            select(Artifact)
                            .where(
                                Artifact.run_id == run_id,
                                Artifact.artifact_type == "code_diff",
                            )
                            .order_by(Artifact.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if run_code_stage
                    else None
                )
                checks_art = (
                    (
                        await session.execute(
                            select(Artifact)
                            .where(
                                Artifact.run_id == run_id,
                                Artifact.artifact_type == "static_check_report",
                            )
                            .order_by(Artifact.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if run_code_stage
                    else None
                )
                verify_art = (
                    (
                        await session.execute(
                            select(Artifact)
                            .where(
                                Artifact.run_id == run_id,
                                Artifact.artifact_type == "verification_result",
                            )
                            .order_by(Artifact.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if stage in {"verify", "e2e"} and case.expected_outcome == "investigated"
                    else None
                )
                events = (
                    (await session.execute(select(AgentEvent).where(AgentEvent.run_id == run_id)))
                    .scalars()
                    .all()
                )

            llm_calls = 0
            tokens = 0
            plan_llm_calls = 0
            plan_tokens = 0
            code_llm_calls = 0
            code_tokens = 0
            verify_llm_calls = 0
            verify_tokens = 0
            sandbox_ts: list[datetime] = []
            detected_quota: QuotaLimitKind | None = _quota_kind_from_reason(db_task.failure_reason)
            for ev in events:
                if ev.event_type in {"sandbox_created", "sandbox_destroyed"}:
                    sandbox_ts.append(ev.created_at)
                if ev.event_type == "llm_call" and isinstance(ev.payload, dict):
                    llm_calls += 1
                    total = ev.payload.get("total_tokens")
                    if isinstance(total, int | float):
                        tokens += int(total)
                    node_name = str(ev.payload.get("node") or "")
                    if node_name in {"create_plan", "repair_plan"}:
                        plan_llm_calls += 1
                        if isinstance(total, int | float):
                            plan_tokens += int(total)
                    elif node_name.startswith("generate_edits"):
                        code_llm_calls += 1
                        if isinstance(total, int | float):
                            code_tokens += int(total)
                    elif node_name in {"repair", "review"}:
                        verify_llm_calls += 1
                        if isinstance(total, int | float):
                            verify_tokens += int(total)
                elif ev.event_type == "run_failed" and isinstance(ev.payload, dict):
                    detected_quota = detected_quota or _quota_kind_from_reason(
                        db_task.failure_reason,
                        ev.payload,
                    )

            sandbox_duration_ms = (
                max(0, int(round((max(sandbox_ts) - min(sandbox_ts)).total_seconds() * 1000)))
                if len(sandbox_ts) >= 2
                else 0
            )
            code_edits_meta = (
                CodeEditsArtifactMetadata.model_validate(edits_art.artifact_metadata)
                if edits_art is not None
                else None
            )
            code_diff_meta = (
                CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)
                if diff_art is not None
                else None
            )
            checks_meta = (
                StaticCheckReport.model_validate(checks_art.artifact_metadata)
                if checks_art is not None
                else None
            )
            verification_res = (
                VerificationResult.model_validate(verify_art.artifact_metadata)
                if verify_art is not None
                else None
            )

            if db_task.failure_reason in _QUOTA_FAILURE_REASONS or detected_quota is not None:
                return PipelineCaseOutcome(
                    status="quota_exhausted",
                    task_id=str(task_id),
                    run_id=str(run_id),
                    commit_sha=target_sha,
                    llm_calls=llm_calls,
                    tokens=tokens,
                    latency_ms=elapsed_ms,
                    failure_reason=db_task.failure_reason,
                    quota_limit_kind=detected_quota or "tpd_exhausted",
                )

            if report_art is None:
                return PipelineCaseOutcome(
                    status="failed",
                    task_id=str(task_id),
                    run_id=str(run_id),
                    commit_sha=target_sha,
                    llm_calls=llm_calls,
                    tokens=tokens,
                    latency_ms=elapsed_ms,
                    failure_reason=db_task.failure_reason or "missing_investigation_report",
                )

            report = InvestigationReport.model_validate(report_art.artifact_metadata)
            plan_meta = (
                PlanArtifactMetadata.model_validate(plan_art.artifact_metadata)
                if plan_art is not None
                else None
            )
            e2e_metrics_val: E2eCaseMetrics | None = None
            if run_e2e_stage:
                async with session_factory() as e2e_session:
                    test_art_rows = (
                        (
                            await e2e_session.execute(
                                select(Artifact)
                                .where(
                                    Artifact.run_id == run_id,
                                    Artifact.artifact_type == "test_run",
                                )
                                .order_by(Artifact.created_at.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    parsed_test_runs = [
                        TestRunResult.model_validate(tr_row.artifact_metadata)
                        for tr_row in test_art_rows
                    ]
                    pr_row = (
                        await e2e_session.execute(
                            select(PullRequest).where(PullRequest.task_id == task_id)
                        )
                    ).scalar_one_or_none()
                e2e_metrics_val = score_case_e2e(
                    task_id=str(task_id),
                    run_id=str(run_id),
                    issue_number=case.issue_number,
                    issue_title=issue.title,
                    plan_meta=plan_meta,
                    diff_meta=code_diff_meta,
                    verification_result=verification_res,
                    test_runs=parsed_test_runs,
                    base_branch=repository.default_branch,
                    max_body_chars=settings.PR_BODY_MAX_CHARS,
                    total_tokens=tokens or report.metadata.tokens,
                    total_llm_calls=llm_calls or report.metadata.llm_calls,
                    duration_ms=elapsed_ms,
                    pr_number=pr_row.pr_number if pr_row is not None else None,
                    pr_url=pr_row.pr_url if pr_row is not None else None,
                )
            if run_code_stage and db_task.status == TaskStatus.FAILED:
                return PipelineCaseOutcome(
                    status="failed",
                    task_id=str(task_id),
                    run_id=str(run_id),
                    commit_sha=report.metadata.commit_sha or target_sha,
                    report=report,
                    plan_metadata=plan_meta,
                    plan_llm_calls=plan_llm_calls,
                    plan_tokens=plan_tokens,
                    plan_approved=plan_approved,
                    code_edits_metadata=code_edits_meta,
                    code_diff_metadata=code_diff_meta,
                    static_check_report=checks_meta,
                    code_llm_calls=code_llm_calls,
                    code_tokens=code_tokens,
                    sandbox_duration_ms=sandbox_duration_ms,
                    coding_failure_reason=db_task.failure_reason,
                    verification_result=verification_res,
                    verify_llm_calls=verify_llm_calls,
                    verify_tokens=verify_tokens,
                    llm_calls=llm_calls or report.metadata.llm_calls,
                    tokens=tokens or report.metadata.tokens,
                    latency_ms=elapsed_ms,
                    failure_reason=db_task.failure_reason,
                )

            return PipelineCaseOutcome(
                status="completed",
                task_id=str(task_id),
                run_id=str(run_id),
                commit_sha=report.metadata.commit_sha or target_sha,
                report=report,
                plan_metadata=plan_meta,
                plan_llm_calls=plan_llm_calls,
                plan_tokens=plan_tokens,
                plan_approved=plan_approved,
                code_edits_metadata=code_edits_meta,
                code_diff_metadata=code_diff_meta,
                static_check_report=checks_meta,
                code_llm_calls=code_llm_calls,
                code_tokens=code_tokens,
                sandbox_duration_ms=sandbox_duration_ms,
                verification_result=verification_res,
                verify_llm_calls=verify_llm_calls,
                verify_tokens=verify_tokens,
                e2e_metrics=e2e_metrics_val,
                llm_calls=llm_calls or report.metadata.llm_calls,
                tokens=tokens or report.metadata.tokens,
                latency_ms=elapsed_ms,
            )

        summary = await execute_evaluation(
            dataset=dataset,
            model=settings.LLM_PRIMARY_MODEL,
            prompt_version=prompt_version,
            commit_sha=commit_sha,
            output_dir=output_dir,
            case_executor=_execute_live_case,
            case_ids=case_ids,
            limit=args.limit,
            dry_run=False,
            pace_seconds=args.pace_seconds,
            stage=stage,
        )
        print(
            f"Evaluation finished: dataset={summary.dataset} model={summary.model} "
            f"ran={summary.ran_cases} skipped_cached={summary.skipped_cached}"
        )
        if summary.stopped_due_to_quota:
            print(
                f"STOPPED EARLY: router reported daily quota exhausted "
                f"({summary.quota_limit_kind}); partial results saved."
            )
        if summary.results_path and summary.summary_path:
            print(f"Results JSON: {summary.results_path}")
            print(f"Summary MD:   {summary.summary_path}")
        return 0
    finally:
        await github_client.aclose()
        await redis_client.aclose()
        await engine.dispose()


async def _unused_dry_run_executor(
    _case: EvalCase,
    _commit_sha: str,
    _model: str,
) -> PipelineCaseOutcome:
    raise AssertionError("case_executor must never be invoked during --dry-run")


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for Phase 3 investigation evaluation."""
    parser = argparse.ArgumentParser(
        description="Run Phase 3 investigation evaluation on a controlled sample repository.",
    )
    parser.add_argument(
        "--dataset",
        default=str(_DEFAULT_DATASET_PATH),
        help="Path to investigation cases JSON dataset.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(_DEFAULT_OUTPUT_DIR),
        help="Directory where results.json and summary.md are written (gitignored).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of selected cases to evaluate in this run.",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="Comma-separated list of case IDs to run (e.g. c1-precise,c6-vague).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate config/cache and print planned actions without invoking models or tasks.",
    )
    parser.add_argument(
        "--pace-seconds",
        type=float,
        default=1.0,
        help="Delay in seconds between live case executions (default: 1.0).",
    )
    parser.add_argument(
        "--commit-sha",
        default=None,
        help="Optional commit SHA override for cache keys (defaults to remote HEAD SHA).",
    )
    parser.add_argument(
        "--stage",
        choices=("investigation", "plan", "code", "verify", "e2e"),
        default="investigation",
        help=(
            "Evaluation stage: 'investigation' (Phase 3), 'plan' (Phase 4), "
            "'code' (Phase 5), 'verify' (Phase 6), or 'e2e' (Phase 7)."
        ),
    )
    parser.add_argument(
        "--allow-eval-plan-approval",
        action="store_true",
        help=(
            "Eval-only flag authorizing programmatic plan approval during --stage code, "
            "--stage verify, and --stage e2e runs. Never used by the product API or UI."
        ),
    )
    parser.add_argument(
        "--create-pr",
        action="store_true",
        help=(
            "When combined with --stage e2e, --allow-eval-final-approval, and "
            "GITHUB_WRITE_ENABLED=true, creates a draft PR in EVAL_REPO_FULL_NAME."
        ),
    )
    parser.add_argument(
        "--allow-eval-final-approval",
        action="store_true",
        help=(
            "Eval-only flag authorizing programmatic final-review approval when "
            "--stage e2e --create-pr is set. Never used by the product API or UI."
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return asyncio.run(_run_cli_live(args))


if __name__ == "__main__":
    raise SystemExit(main())
