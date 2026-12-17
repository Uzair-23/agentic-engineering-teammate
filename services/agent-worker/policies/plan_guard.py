"""Execution guard enforcing human plan approval before any coding step.

IMPORTANT (Phase 5 Contract):
The Phase 5 coding entry point MUST call ``require_approved_plan(session, task_id)``
first—before provisioning a sandbox, checking out a writable branch, or modifying any
repository files.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from app.models import Approval, Artifact, TaskRun
from pydantic import ValidationError
from shared_schemas import PlanArtifactMetadata, compute_plan_hash
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class PlanApprovalGuardError(RuntimeError):
    """Raised when no valid, approved, unexpired, hash-matching latest plan exists."""


async def require_approved_plan(
    session: AsyncSession,
    task_id: UUID,
    *,
    now: datetime | None = None,
) -> Artifact:
    """Return the latest `implementation_plan` Artifact only if validly approved.

    The Phase 5 coding entry point MUST call this function first before any code
    modification or sandbox creation.
    """
    current_time = now if now is not None else datetime.now(UTC)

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
        raise PlanApprovalGuardError(f"No implementation_plan artifact exists for task {task_id}")

    try:
        meta = PlanArtifactMetadata.model_validate(latest_artifact.artifact_metadata)
    except ValidationError as exc:
        raise PlanApprovalGuardError(
            f"Latest plan artifact {latest_artifact.id} failed schema validation"
        ) from exc

    if not meta.validation.valid:
        raise PlanApprovalGuardError(
            f"Latest plan artifact {latest_artifact.id} did not pass plan validation"
        )

    recomputed_hash = compute_plan_hash(meta.plan)
    if recomputed_hash != meta.content_hash:
        raise PlanApprovalGuardError(
            f"Stored plan artifact {latest_artifact.id} hash mismatch (content modified)"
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
        raise PlanApprovalGuardError(
            f"No approval record found for latest plan artifact {latest_artifact.id}"
        )

    if approval.decision != "approved" or approval.status != "approved":
        raise PlanApprovalGuardError(
            f"Latest plan approval is not approved (status={approval.status!r}, "
            f"decision={approval.decision!r})"
        )

    if approval.decided_at is None:
        raise PlanApprovalGuardError("Approval record is missing decided_at timestamp")

    if approval.expires_at is None or approval.expires_at <= current_time:
        raise PlanApprovalGuardError("Plan approval has expired")

    if approval.decided_at > approval.expires_at:
        raise PlanApprovalGuardError("Plan approval was decided after expiration")

    if approval.plan_version != meta.version:
        raise PlanApprovalGuardError(
            f"Approval plan_version {approval.plan_version} does not match "
            f"latest plan version {meta.version}"
        )

    if approval.plan_hash != recomputed_hash:
        raise PlanApprovalGuardError("Approval plan_hash does not match stored plan content hash")

    return latest_artifact
