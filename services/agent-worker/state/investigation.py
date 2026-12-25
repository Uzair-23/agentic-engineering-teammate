from __future__ import annotations

from typing import TypedDict


class InvestigationState(TypedDict, total=False):
    """Reference-only LangGraph state for Phase 3 investigation and Phase 4 planning.

    Large payloads (issue snapshots, file inventories, evidence snippets, reports, and
    implementation plans) are persisted as PostgreSQL `Artifact` rows; this state stores
    only artifact UUIDs, commit SHAs, file paths, hashes, and scalar counters.
    """

    task_id: str
    run_id: str
    repo_path: str | None
    commit_sha: str | None

    issue_snapshot_artifact_id: str
    issue_understanding_artifact_id: str | None
    repo_recon_artifact_id: str | None
    discovered_files_artifact_id: str | None
    evidence_artifact_id: str | None
    draft_report_artifact_id: str | None
    final_report_artifact_id: str | None

    plan_draft_artifact_id: str | None
    plan_artifact_id: str | None
    plan_version: int
    plan_hash: str | None
    plan_valid: bool
    plan_blocking_errors: list[str]
    plan_repair_attempts: int
    revision_round: int
    previous_plan_artifact_id: str | None
    reviewer_feedback: str | None
    approval_id: str | None
    approval_decision: str | None

    sandbox_run_id: str | None
    sandbox_active: bool
    sandbox_branch: str | None
    sandbox_base_sha: str | None
    inspected_context_artifact_id: str | None
    candidate_edits_artifact_id: str | None
    edit_retry_count: int
    edit_error_feedback: str | None
    code_edits_artifact_id: str | None
    code_diff_artifact_id: str | None
    static_check_report_artifact_id: str | None
    static_checks_passed: bool | None

    test_setup_artifact_id: str | None
    selected_tests_artifact_id: str | None
    baseline_test_artifact_id: str | None
    relevant_test_artifact_id: str | None
    broad_test_artifact_id: str | None
    rerun_test_artifact_id: str | None
    test_run_artifact_ids: list[str]
    test_outcome: str | None
    repair_attempts: int
    repair_history_artifact_ids: list[str]
    repair_decision_action: str | None
    review_report_artifact_id: str | None
    verification_result_artifact_id: str | None
    verification_result_hash: str | None
    verification_outcome: str | None
    verification_reasons: list[str]
    final_review_approval_id: str | None
    final_review_decision: str | None
    pull_request_id: str | None
    pull_request_url: str | None
    publish_warnings: list[str]

    candidate_paths: list[str]
    needs_clarification_early: bool
    out_of_scope_early: bool
    verified_evidence_count: int
    refine_attempts: int
    llm_calls: int
    tokens_used: int

    outcome: str | None
    current_stage: str
    failure_reason: str | None
    cancelled: bool
