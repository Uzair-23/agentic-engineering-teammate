"""Execution guard enforcing human final review approval before any GitHub write."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.models import Approval, Artifact, TaskRun
from pydantic import ValidationError
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    VerificationResult,
    compute_canonical_hash,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class FinalReviewApprovalGuardError(RuntimeError):
    """Raised when no valid, approved, unexpired, hash-matching final_review Approval exists."""


async def require_approved_final_review(
    session: AsyncSession,
    task_id: UUID,
    *,
    now: datetime | None = None,
) -> Approval:
    """Return the `final_review` Approval only if approved, unexpired, and hash-matched.

    Every GitHub write path MUST call this function first before minting write tokens
    or issuing any GitHub write API calls.
    """
    current_time = now if now is not None else datetime.now(UTC)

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
        raise FinalReviewApprovalGuardError(
            f"No verification_result artifact exists for task {task_id}"
        )

    try:
        ver_result = VerificationResult.model_validate(ver_artifact.artifact_metadata)
    except ValidationError as exc:
        raise FinalReviewApprovalGuardError(
            f"Latest verification_result artifact {ver_artifact.id} failed schema validation"
        ) from exc

    if ver_result.outcome != "ready_for_review":
        raise FinalReviewApprovalGuardError(
            f"Verification outcome is {ver_result.outcome!r}; "
            "only 'ready_for_review' tasks can be approved for PR publishing"
        )

    recomputed_ver_hash = compute_canonical_hash(ver_result)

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
        raise FinalReviewApprovalGuardError(f"No code_diff artifact exists for task {task_id}")

    try:
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_artifact.artifact_metadata)
    except ValidationError as exc:
        raise FinalReviewApprovalGuardError(
            f"Latest code_diff artifact {diff_artifact.id} failed schema validation"
        ) from exc

    file_stats = [
        CodeDiffFileStat(
            path=f.path,
            insertions=f.insertions,
            deletions=f.deletions,
            status=f.status,
        )
        for f in diff_meta.files
    ]
    diff_payload: dict[str, Any] = {
        "base_sha": diff_meta.base_sha,
        "branch_name": diff_meta.branch_name,
        "files_changed": diff_meta.files_changed,
        "insertions": diff_meta.insertions,
        "deletions": diff_meta.deletions,
        "files": [s.model_dump(mode="json") for s in file_stats],
        "diff_text": diff_meta.diff_text,
        "truncated": diff_meta.truncated,
    }
    recomputed_diff_hash = compute_canonical_hash(diff_payload)
    if recomputed_diff_hash != diff_meta.content_hash:
        raise FinalReviewApprovalGuardError(
            f"Stored code_diff artifact {diff_artifact.id} hash mismatch (content modified)"
        )

    if ver_result.diff_hash != recomputed_diff_hash:
        raise FinalReviewApprovalGuardError(
            "Verification result diff_hash does not match latest code_diff content_hash"
        )
    if ver_result.base_sha != diff_meta.base_sha:
        raise FinalReviewApprovalGuardError(
            "Verification result base_sha does not match latest code_diff base_sha"
        )

    approval = (
        await session.execute(
            select(Approval)
            .join(TaskRun, Approval.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Approval.approval_type == "final_review",
            )
            .order_by(Approval.created_at.desc(), Approval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if approval is None:
        raise FinalReviewApprovalGuardError(
            f"No final_review approval record found for task {task_id}"
        )

    if approval.decision != "approved" or approval.status != "approved":
        raise FinalReviewApprovalGuardError(
            f"Latest final_review approval is not approved "
            f"(status={approval.status!r}, decision={approval.decision!r})"
        )

    if approval.decided_at is None:
        raise FinalReviewApprovalGuardError("Final review approval is missing decided_at timestamp")

    if approval.expires_at is None or approval.expires_at <= current_time:
        raise FinalReviewApprovalGuardError("Final review approval has expired")

    if approval.decided_at > approval.expires_at:
        raise FinalReviewApprovalGuardError("Final review approval was decided after expiration")

    if approval.diff_hash != recomputed_diff_hash:
        raise FinalReviewApprovalGuardError(
            "Final review approval diff_hash does not match latest code_diff hash"
        )
    if approval.verification_result_hash != recomputed_ver_hash:
        raise FinalReviewApprovalGuardError(
            "Final review approval verification_result_hash does not match stored verification"
        )
    if approval.base_sha != diff_meta.base_sha:
        raise FinalReviewApprovalGuardError(
            "Final review approval base_sha does not match latest code_diff base_sha"
        )

    return approval
