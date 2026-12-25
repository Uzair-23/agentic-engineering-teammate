"""Persistent sandbox recovery (`ensure_sandbox`) for verification, repair, and Phase 7."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.models import Artifact
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    compute_canonical_hash,
)
from sqlalchemy import select

from tools.sandbox_client import SandboxMetadata, SandboxNotFoundError

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext


async def ensure_sandbox(
    ctx: WorkerExecutionContext,
    *,
    sandbox_run_id: str,
    base_sha: str,
    allowed_paths: list[str],
) -> SandboxMetadata:
    """Return an active sandbox for `sandbox_run_id`, rematerializing from artifacts if gone.

    If the sandbox container is missing (expired, timed out, or resumed after human review),
    recreates it from `base_sha`, re-applies all stored `code_edits` artifacts in order
    (initial edits + each repair attempt), and verifies the resulting diff hash equals the
    latest stored `code_diff` artifact hash. Raises WorkerStageError(SANDBOX_STATE_MISMATCH)
    on mismatch.
    """
    from worker.runner import WorkerStageError

    sandbox = ctx.sandbox_client
    if sandbox is None:
        raise WorkerStageError(
            "SandboxClient is not configured",
            failure_reason="SANDBOX_ERROR",
            stage=ctx.current_stage,
        )

    try:
        info = await sandbox.get_sandbox(sandbox_run_id)
        ctx.active_sandbox_run_id = sandbox_run_id
        return info
    except SandboxNotFoundError:
        pass

    async with ctx.session_factory() as session:
        edits_rows = (
            (
                await session.execute(
                    select(Artifact)
                    .where(
                        Artifact.run_id == ctx.run_id,
                        Artifact.artifact_type == "code_edits",
                    )
                    .order_by(Artifact.created_at.asc(), Artifact.id.asc())
                )
            )
            .scalars()
            .all()
        )
        latest_diff_row = (
            await session.execute(
                select(Artifact)
                .where(
                    Artifact.run_id == ctx.run_id,
                    Artifact.artifact_type == "code_diff",
                )
                .order_by(Artifact.created_at.desc(), Artifact.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    info = await sandbox.create_sandbox(
        run_id=sandbox_run_id,
        task_id=str(ctx.task_id),
        installation_id=ctx.installation.installation_id,
        owner=ctx.repository.owner,
        name=ctx.repository.name,
        base_sha=base_sha,
    )
    ctx.active_sandbox_run_id = sandbox_run_id

    for row in edits_rows:
        edits_meta = CodeEditsArtifactMetadata.model_validate(row.artifact_metadata)
        if edits_meta.edits:
            await sandbox.apply_patch(
                sandbox_run_id,
                edits=edits_meta.edits,
                allowed_paths=allowed_paths,
            )

    if latest_diff_row is not None:
        expected_diff = CodeDiffArtifactMetadata.model_validate(latest_diff_row.artifact_metadata)
        actual_diff = await sandbox.get_git_diff(sandbox_run_id)
        file_stats = [
            CodeDiffFileStat(
                path=f.path,
                insertions=f.insertions,
                deletions=f.deletions,
                status=f.status,
            )
            for f in actual_diff.files
        ]
        diff_payload: dict[str, Any] = {
            "base_sha": actual_diff.base_sha,
            "branch_name": actual_diff.branch_name,
            "files_changed": actual_diff.files_changed,
            "insertions": actual_diff.insertions,
            "deletions": actual_diff.deletions,
            "files": [stat.model_dump(mode="json") for stat in file_stats],
            "diff_text": actual_diff.diff_text,
            "truncated": actual_diff.truncated,
        }
        actual_hash = compute_canonical_hash(diff_payload)
        if actual_hash != expected_diff.content_hash:
            raise WorkerStageError(
                "Rematerialized sandbox diff hash does not match latest stored code_diff "
                f"(expected={expected_diff.content_hash}, actual={actual_hash})",
                failure_reason="SANDBOX_STATE_MISMATCH",
                stage=ctx.current_stage,
            )

    await ctx.audit.record_event(
        ctx.run_id,
        agent="worker",
        event_type="sandbox_rematerialized",
        payload={
            "sandbox_run_id": sandbox_run_id,
            "base_sha": base_sha,
            "edits_replayed": len(edits_rows),
        },
    )
    return info
