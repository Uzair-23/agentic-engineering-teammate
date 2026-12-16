from __future__ import annotations

from typing import TypedDict


class InvestigationState(TypedDict, total=False):
    """Reference-only LangGraph state for Phase 3 issue investigation.

    Large payloads (issue snapshots, file inventories, evidence snippets, and draft/final
    reports) are persisted as PostgreSQL `Artifact` rows; this state stores only artifact
    UUIDs, commit SHAs, file paths, and scalar counters.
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
