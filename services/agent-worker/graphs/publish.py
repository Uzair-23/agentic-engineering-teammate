"""Phase 7 Stage B: Final review approval gate and idempotent draft PR publish nodes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    PullRequest,
    Task,
    TaskRun,
    TaskStatus,
)
from github_client import (
    Conflict,
    DraftPRUnsupported,
    GitHubClient,
    GitHubClientError,
    GitHubCompareResult,
    GitHubPullRequest,
    GitHubTreeEntry,
    NotFound,
    PermissionDenied,
    PermissionMissing,
    RateLimited,
    Upstream,
    Validation,
    WriteDisabledError,
)
from langgraph.types import interrupt
from pydantic import ValidationError
from shared_schemas import (
    CodeDiffArtifactMetadata,
    ImplementationPlan,
    PRClaimInputs,
    PRCompareSummary,
    PRContentInputs,
    PRTestRunClaim,
    TestRunResult,
    VerificationResult,
    build_pr_body,
    build_pr_title,
    compute_canonical_hash,
    sanitize_untrusted_text,
    verify_pr_claims,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from policies.edit_validation import approved_scope_paths
from policies.final_review_guard import (
    FinalReviewApprovalGuardError,
    require_approved_final_review,
)
from state.investigation import InvestigationState
from tools.sandbox_recovery import ensure_sandbox

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext


class PublishStepError(RuntimeError):
    """Typed publish-stage error mapped to durable failure_reason and retryability."""

    def __init__(
        self,
        message: str,
        *,
        failure_reason: str,
        stage: str,
        auto_retryable: bool = False,
        park_retryable: bool = True,
        head_modified_externally: bool = False,
    ) -> None:
        super().__init__(message)
        self.failure_reason = failure_reason
        self.stage = stage
        self.auto_retryable = auto_retryable
        self.park_retryable = park_retryable
        self.head_modified_externally = head_modified_externally


@dataclass
class PublishContextData:
    """In-memory per-attempt working state (never persisted to LangGraph checkpoints)."""

    exported_files: list[dict[str, Any]] = field(default_factory=list)
    compare_result: GitHubCompareResult | None = None
    overlapping_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def derive_pr_branch_name(prefix: str, task_id: uuid.UUID, run_id: uuid.UUID) -> str:
    """Build deterministic task/run branch name using configured PR_BRANCH_PREFIX."""
    clean_prefix = prefix.strip() or "agent/"
    if not clean_prefix.endswith("/"):
        clean_prefix = f"{clean_prefix}/"
    task_short = re.sub(r"[^a-z0-9]", "", str(task_id).lower())[:8] or "task"
    run_short = re.sub(r"[^a-z0-9]", "", str(run_id).lower())[:8] or "run"
    return f"{clean_prefix}{task_short}-{run_short}"


def _map_github_publish_error(
    exc: GitHubClientError,
    *,
    stage: str,
    default_reason: str = "PR_CREATE_FAILED",
) -> PublishStepError:
    if isinstance(exc, WriteDisabledError):
        return PublishStepError(
            "GitHub write operations are disabled (GITHUB_WRITE_ENABLED=false)",
            failure_reason="GITHUB_WRITE_DISABLED",
            stage=stage,
            auto_retryable=False,
            park_retryable=True,
        )
    if isinstance(exc, (PermissionMissing, PermissionDenied)):
        return PublishStepError(
            str(exc),
            failure_reason="GITHUB_PERMISSION_NOT_GRANTED",
            stage=stage,
            auto_retryable=False,
            park_retryable=True,
        )
    if isinstance(exc, RateLimited):
        return PublishStepError(
            str(exc),
            failure_reason="GITHUB_RATE_LIMITED",
            stage=stage,
            auto_retryable=True,
            park_retryable=True,
        )
    if isinstance(exc, DraftPRUnsupported):
        return PublishStepError(
            str(exc),
            failure_reason="DRAFT_PR_UNSUPPORTED",
            stage=stage,
            auto_retryable=False,
            park_retryable=True,
        )
    if isinstance(exc, Conflict):
        return PublishStepError(
            str(exc),
            failure_reason="BRANCH_CONFLICT",
            stage=stage,
            auto_retryable=False,
            park_retryable=True,
        )
    if isinstance(exc, Upstream):
        return PublishStepError(
            str(exc),
            failure_reason=default_reason,
            stage=stage,
            auto_retryable=True,
            park_retryable=True,
        )
    if isinstance(exc, (NotFound, Validation)):
        return PublishStepError(
            str(exc),
            failure_reason=default_reason,
            stage=stage,
            auto_retryable=False,
            park_retryable=True,
        )
    return PublishStepError(
        str(exc),
        failure_reason=default_reason,
        stage=stage,
        auto_retryable=False,
        park_retryable=True,
    )


async def _load_latest_artifact(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    artifact_type: str,
) -> Artifact:
    art = (
        await session.execute(
            select(Artifact)
            .where(
                Artifact.run_id == run_id,
                Artifact.artifact_type == artifact_type,
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if art is None:
        raise RuntimeError(f"Missing {artifact_type} artifact for run {run_id}")
    return art


async def _load_test_run_claims(
    session: AsyncSession,
    *,
    run_id: uuid.UUID,
    verification: VerificationResult,
) -> list[PRTestRunClaim]:
    rows = (
        (
            await session.execute(
                select(Artifact)
                .where(
                    Artifact.run_id == run_id,
                    Artifact.artifact_type == "test_run",
                )
                .order_by(Artifact.created_at.asc(), Artifact.id.asc())
            )
        )
        .scalars()
        .all()
    )
    claims: list[PRTestRunClaim] = []
    seen_phases: set[tuple[str, str]] = set()

    # Prefer verified test_runs from verification_result when present (carries baseline origin).
    for raw_tr in verification.test_runs:
        tr = TestRunResult.model_validate(raw_tr)
        key = (tr.phase, tr.command)
        seen_phases.add(key)
        pre_existing = [f.test_id for f in tr.failures if f.origin == "pre_existing"]
        excerpt_parts = [
            f"{f.test_id}: {f.message}".strip() for f in tr.failures[:3] if f.message or f.excerpt
        ]
        claims.append(
            PRTestRunClaim(
                phase=tr.phase,
                command=tr.command,
                exit_code=tr.exit_code,
                classification=tr.classification,
                counts=tr.counts,
                flaky=tr.flaky,
                pre_existing_failures=pre_existing,
                output_excerpt="\n".join(excerpt_parts),
            )
        )

    for row in rows:
        try:
            tr = TestRunResult.model_validate(row.artifact_metadata)
        except ValidationError:
            # Skip non-TestRunResult rows (e.g. aggregate_tests_node summary).
            continue
        key = (tr.phase, tr.command)
        if key in seen_phases:
            continue
        seen_phases.add(key)
        pre_existing = [f.test_id for f in tr.failures if f.origin == "pre_existing"]
        claims.append(
            PRTestRunClaim(
                phase=tr.phase,
                command=tr.command,
                exit_code=tr.exit_code,
                classification=tr.classification,
                counts=tr.counts,
                flaky=tr.flaky,
                pre_existing_failures=pre_existing,
            )
        )
    return claims


async def _acquire_or_create_pr_row(
    session: AsyncSession,
    *,
    task: Task,
    run_id: uuid.UUID,
    repository_id: uuid.UUID,
    branch_name: str,
    base_sha: str,
    base_branch: str,
) -> PullRequest:
    try:
        stmt = (
            pg_insert(PullRequest)
            .values(
                id=uuid.uuid4(),
                task_id=task.id,
                run_id=run_id,
                repository_id=repository_id,
                branch_name=branch_name,
                base_sha=base_sha,
                base_branch=base_branch,
                publish_state="PENDING",
                attempts=0,
                head_modified_externally=False,
            )
            .on_conflict_do_nothing(index_elements=["task_id"])
        )
        await session.execute(stmt)
    except Exception:
        existing = (
            await session.execute(
                select(PullRequest).where(PullRequest.task_id == task.id).with_for_update()
            )
        ).scalar_one_or_none()
        if existing is None:
            pr_row = PullRequest(
                id=uuid.uuid4(),
                task_id=task.id,
                run_id=run_id,
                repository_id=repository_id,
                branch_name=branch_name,
                base_sha=base_sha,
                base_branch=base_branch,
                publish_state="PENDING",
                attempts=0,
                head_modified_externally=False,
            )
            session.add(pr_row)
            await session.flush()
            return pr_row
        return existing

    return (
        await session.execute(
            select(PullRequest).where(PullRequest.task_id == task.id).with_for_update()
        )
    ).scalar_one()


def build_final_review_node(
    ctx: WorkerExecutionContext,
) -> Callable[[InvestigationState], Awaitable[dict[str, Any]]]:
    """Construct the Phase 7 `await_final_review` LangGraph node."""

    async def await_final_review_node(state: InvestigationState) -> dict[str, Any]:
        await ctx.check_cancelled("await_final_review")
        ctx.current_stage = "await_final_review"

        outcome = str(state.get("verification_outcome") or "needs_human_review")
        if outcome != "ready_for_review":
            return {
                "final_review_decision": None,
                "current_stage": "needs_human_review",
            }

        ver_art_id = uuid.UUID(str(state["verification_result_artifact_id"]))
        diff_art_id = uuid.UUID(str(state["code_diff_artifact_id"]))

        async with ctx.session_factory() as session:
            ver_art = (
                await session.execute(select(Artifact).where(Artifact.id == ver_art_id))
            ).scalar_one()
            diff_art = (
                await session.execute(select(Artifact).where(Artifact.id == diff_art_id))
            ).scalar_one()
            ver_result = VerificationResult.model_validate(ver_art.artifact_metadata)
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)
            ver_hash = str(
                state.get("verification_result_hash") or compute_canonical_hash(ver_result)
            )
            diff_hash = diff_meta.content_hash
            base_sha = diff_meta.base_sha

            approval = (
                await session.execute(
                    select(Approval)
                    .where(
                        Approval.run_id == ctx.run_id,
                        Approval.approval_type == "final_review",
                        Approval.diff_hash == diff_hash,
                        Approval.verification_result_hash == ver_hash,
                    )
                    .order_by(Approval.created_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

            if approval is None:
                now = datetime.now(UTC)
                expires_at = now + timedelta(minutes=ctx.settings.FINAL_REVIEW_TIMEOUT_MINUTES)
                approval = Approval(
                    id=uuid.uuid4(),
                    run_id=ctx.run_id,
                    approval_type="final_review",
                    status="pending",
                    diff_artifact_id=diff_art_id,
                    verification_artifact_id=ver_art_id,
                    diff_hash=diff_hash,
                    verification_result_hash=ver_hash,
                    base_sha=base_sha,
                    expires_at=expires_at,
                )
                session.add(approval)

                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one_or_none()
                if task is not None:
                    task.status = TaskStatus.AWAITING_HUMAN_REVIEW
                    task.current_stage = "ready_for_review"
                if run is not None:
                    run.status = TaskStatus.AWAITING_HUMAN_REVIEW

                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="verification",
                        event_type="final_review_requested",
                        payload={
                            "approval_id": str(approval.id),
                            "diff_artifact_id": str(diff_art_id),
                            "verification_artifact_id": str(ver_art_id),
                            "diff_hash": diff_hash,
                            "verification_result_hash": ver_hash,
                            "base_sha": base_sha,
                            "expires_at": expires_at.isoformat(),
                        },
                    )
                )
                await session.commit()

            approval_id = approval.id

        _ = interrupt(
            {
                "approval_id": str(approval_id),
                "approval_type": "final_review",
                "diff_hash": diff_hash,
                "verification_result_hash": ver_hash,
                "base_sha": base_sha,
            }
        )

        # Resumed: read Approval row from PostgreSQL as the single source of truth.
        async with ctx.session_factory() as session:
            fresh = (
                await session.execute(
                    select(Approval)
                    .where(Approval.id == approval_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if fresh is None or fresh.decision is None:
                raise RuntimeError(
                    f"Final review approval {approval_id} has no decision on checkpoint resume"
                )

            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
            ).scalar_one()
            now = datetime.now(UTC)

            if fresh.decision == "approved":
                task.status = TaskStatus.CREATING_PR
                task.current_stage = "creating_pr"
                task.failure_reason = None
                run.status = TaskStatus.CREATING_PR
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="publish",
                        event_type="final_review_approved",
                        payload={
                            "approval_id": str(fresh.id),
                            "diff_hash": diff_hash,
                            "verification_result_hash": ver_hash,
                            "base_sha": base_sha,
                            "decided_by": str(fresh.decided_by) if fresh.decided_by else None,
                        },
                    )
                )
                await session.commit()
                return {
                    "final_review_approval_id": str(fresh.id),
                    "final_review_decision": "approved",
                    "verification_result_hash": ver_hash,
                    "current_stage": "creating_pr",
                }

            if fresh.decision == "rejected":
                task.status = TaskStatus.CANCELLED
                task.failure_reason = "FINAL_REVIEW_REJECTED"
                task.current_stage = "await_final_review"
                run.status = TaskStatus.CANCELLED
                if run.completed_at is None:
                    run.completed_at = now
                if fresh.applied_at is None:
                    fresh.applied_at = now
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="verification",
                        event_type="final_review_rejected",
                        payload={
                            "approval_id": str(fresh.id),
                            "diff_hash": diff_hash,
                            "verification_result_hash": ver_hash,
                            "comment": fresh.comment,
                        },
                    )
                )
                await session.commit()
                return {
                    "final_review_approval_id": str(fresh.id),
                    "final_review_decision": "rejected",
                    "failure_reason": "FINAL_REVIEW_REJECTED",
                    "current_stage": "await_final_review",
                }

            raise RuntimeError(f"Unsupported final_review decision: {fresh.decision!r}")

    return await_final_review_node


def build_publish_nodes(
    ctx: WorkerExecutionContext,
    *,
    github_client: GitHubClient,
    work_data: PublishContextData | None = None,
) -> dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]]:
    """Construct resumable, idempotent Phase 7 draft PR publish nodes bound to `ctx`."""
    from worker.runner import WorkerStageError

    shared = work_data if work_data is not None else PublishContextData()

    async def _enter_publish_node(node_name: str, state: InvestigationState) -> None:
        await ctx.check_cancelled(node_name)
        prev_stage = state.get("current_stage")
        ctx.current_stage = node_name
        async with ctx.session_factory() as session:
            task = (
                await session.execute(select(Task).where(Task.id == ctx.task_id))
            ).scalar_one_or_none()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
            ).scalar_one_or_none()
            if task is not None:
                task.status = TaskStatus.CREATING_PR
                task.current_stage = node_name
            if run is not None:
                run.status = TaskStatus.CREATING_PR
            session.add(
                AgentEvent(
                    run_id=ctx.run_id,
                    agent="publish",
                    event_type="node_transition",
                    payload={
                        "node": node_name,
                        "from_stage": prev_stage,
                        "to_stage": node_name,
                        "status": TaskStatus.CREATING_PR.value,
                    },
                )
            )
            await session.commit()

    async def pre_publish_checks_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("pre_publish_checks", state)
        started = time.perf_counter()

        async with ctx.session_factory() as session:
            approval = await require_approved_final_review(session, ctx.task_id)
            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            inst = (
                await session.execute(
                    select(GitHubInstallation).where(GitHubInstallation.id == ctx.installation.id)
                )
            ).scalar_one_or_none()
            diff_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="code_diff"
            )
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)

            branch_name = derive_pr_branch_name(
                ctx.settings.PR_BRANCH_PREFIX, ctx.task_id, ctx.run_id
            )
            pr_row = await _acquire_or_create_pr_row(
                session,
                task=task,
                run_id=ctx.run_id,
                repository_id=ctx.repository.id,
                branch_name=branch_name,
                base_sha=diff_meta.base_sha,
                base_branch=ctx.repository.default_branch,
            )
            pr_row.attempts += 1
            pr_id = pr_row.id
            await session.commit()

        if not ctx.settings.GITHUB_WRITE_ENABLED:
            raise PublishStepError(
                "GitHub write operations are disabled (GITHUB_WRITE_ENABLED=false)",
                failure_reason="GITHUB_WRITE_DISABLED",
                stage="pre_publish_checks",
                auto_retryable=False,
                park_retryable=True,
            )

        if inst is None or inst.deleted_at is not None or inst.suspended_at is not None:
            raise PublishStepError(
                "GitHub installation is inactive or suspended",
                failure_reason="GITHUB_PERMISSION_NOT_GRANTED",
                stage="pre_publish_checks",
                auto_retryable=False,
                park_retryable=True,
            )

        try:
            remote_inst = await github_client.get_installation(ctx.installation.installation_id)
            if remote_inst.suspended_at is not None:
                raise PublishStepError(
                    "GitHub installation is suspended on GitHub",
                    failure_reason="GITHUB_PERMISSION_NOT_GRANTED",
                    stage="pre_publish_checks",
                    auto_retryable=False,
                    park_retryable=True,
                )
            await github_client.get_commit(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                diff_meta.base_sha,
            )
            cmp_res = await github_client.compare_commits(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                base=diff_meta.base_sha,
                head=ctx.repository.default_branch,
                max_files=100,
            )
        except NotFound as exc:
            raise PublishStepError(
                f"Base commit {diff_meta.base_sha} is unavailable on GitHub",
                failure_reason="BASE_COMMIT_UNAVAILABLE",
                stage="pre_publish_checks",
                auto_retryable=False,
                park_retryable=True,
            ) from exc
        except GitHubClientError as exc:
            raise _map_github_publish_error(
                exc, stage="pre_publish_checks", default_reason="BASE_COMMIT_UNAVAILABLE"
            ) from exc

        if cmp_res.status not in {"identical", "behind"}:
            raise PublishStepError(
                f"Base commit {diff_meta.base_sha} is not in {ctx.repository.default_branch!r} "
                f"history (compare status={cmp_res.status!r})",
                failure_reason="BASE_COMMIT_UNAVAILABLE",
                stage="pre_publish_checks",
                auto_retryable=False,
                park_retryable=True,
            )

        our_files = {f.path for f in diff_meta.files}
        overlapping = sorted(our_files & set(cmp_res.files))
        warnings: list[str] = []
        if cmp_res.behind_by > 0:
            warnings.append(f"default_branch_advanced:{cmp_res.behind_by}")
        if overlapping:
            warnings.append(f"overlapping_upstream_files:{','.join(overlapping[:10])}")

        shared.compare_result = cmp_res
        shared.overlapping_files = overlapping
        shared.warnings = warnings

        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="pre_publish_checks",
            input_summary={
                "approval_id": str(approval.id),
                "pull_request_id": str(pr_id),
                "base_sha": diff_meta.base_sha,
                "compare_status": cmp_res.status,
                "behind_by": cmp_res.behind_by,
                "warnings": warnings,
            },
            status="succeeded",
            duration_ms=duration_ms,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="publish",
            event_type="pre_publish_checks_passed",
            payload={
                "pull_request_id": str(pr_id),
                "base_sha": diff_meta.base_sha,
                "compare_status": cmp_res.status,
                "behind_by": cmp_res.behind_by,
                "overlapping_files": overlapping,
            },
        )
        return {
            "pull_request_id": str(pr_id),
            "publish_warnings": warnings,
            "current_stage": "pre_publish_checks",
        }

    async def materialize_files_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("materialize_files", state)
        started = time.perf_counter()

        async with ctx.session_factory() as session:
            await require_approved_final_review(session, ctx.task_id)
            pr_row = (
                await session.execute(select(PullRequest).where(PullRequest.task_id == ctx.task_id))
            ).scalar_one()
            if pr_row.publish_state in {"COMMIT_CREATED", "BRANCH_CREATED", "PR_CREATED"} and (
                pr_row.commit_sha is not None
            ):
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="publish",
                    event_type="publish_materialize_skipped",
                    payload={
                        "pull_request_id": str(pr_row.id),
                        "publish_state": pr_row.publish_state,
                        "commit_sha": pr_row.commit_sha,
                    },
                )
                return {"current_stage": "materialize_files"}

            plan_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="implementation_plan"
            )
            diff_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="code_diff"
            )
            plan_raw = plan_art.artifact_metadata
            plan = ImplementationPlan.model_validate(plan_raw.get("plan") or plan_raw)
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)

        sandbox = ctx.sandbox_client
        if sandbox is None:
            raise WorkerStageError(
                "SandboxClient is not configured for publish materialization",
                failure_reason="SANDBOX_ERROR",
                stage="materialize_files",
            )

        sandbox_run_id = str(state.get("sandbox_run_id") or ctx.run_id)
        allowed_paths = approved_scope_paths(plan)

        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=diff_meta.base_sha,
                allowed_paths=allowed_paths,
            )
            exported = await sandbox.export_changed_files(
                sandbox_run_id,
                allowed_paths=allowed_paths,
            )
        finally:
            try:
                destroyed = await sandbox.destroy_sandbox(sandbox_run_id)
            except Exception:
                destroyed = False
            ctx.active_sandbox_run_id = None
            await ctx.audit.record_event(
                ctx.run_id,
                agent="publish",
                event_type="sandbox_destroyed",
                payload={
                    "sandbox_run_id": sandbox_run_id,
                    "destroyed": destroyed,
                    "stage": "materialize_files",
                },
            )

        if exported.diff_hash != diff_meta.content_hash:
            raise WorkerStageError(
                "Exported sandbox diff hash does not match approved code_diff hash",
                failure_reason="SANDBOX_STATE_MISMATCH",
                stage="materialize_files",
            )

        verified_entries: list[dict[str, Any]] = []
        for f in exported.files:
            raw_bytes = base64.b64decode(f.content_base64, validate=True)
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != f.sha256 or len(raw_bytes) != f.size:
                raise WorkerStageError(
                    f"Exported file hash/size mismatch for {f.path!r}",
                    failure_reason="SANDBOX_STATE_MISMATCH",
                    stage="materialize_files",
                )
            verified_entries.append(
                {
                    "path": f.path,
                    "sha256": f.sha256,
                    "size": f.size,
                    "content_base64": f.content_base64,
                }
            )

        shared.exported_files = verified_entries
        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="materialize_files",
            input_summary={
                "files_count": len(verified_entries),
                "diff_hash": exported.diff_hash,
            },
            status="succeeded",
            duration_ms=duration_ms,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="publish",
            event_type="publish_files_materialized",
            payload={
                "files_count": len(verified_entries),
                "diff_hash": exported.diff_hash,
            },
        )
        return {"current_stage": "materialize_files"}

    async def create_commit_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("create_commit", state)
        started = time.perf_counter()

        async with ctx.session_factory() as session:
            await require_approved_final_review(session, ctx.task_id)
            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.task_id == ctx.task_id).with_for_update()
                )
            ).scalar_one()
            if (
                pr_row.publish_state in {"COMMIT_CREATED", "BRANCH_CREATED", "PR_CREATED"}
                and pr_row.commit_sha is not None
                and pr_row.tree_sha is not None
            ):
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="publish",
                    event_type="publish_commit_reused",
                    payload={
                        "pull_request_id": str(pr_row.id),
                        "commit_sha": pr_row.commit_sha,
                        "tree_sha": pr_row.tree_sha,
                    },
                )
                return {"current_stage": "create_commit"}
            base_sha = pr_row.base_sha
            pr_id = pr_row.id
            issue_number = task.issue_number
            issue_title = task.issue_title

        try:
            write_token = await github_client.get_contents_write_token(
                ctx.installation.installation_id,
                repository=ctx.repository.name,
            )
            base_commit = await github_client.get_commit(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                base_sha,
                token=write_token,
            )
            tree_entries: list[GitHubTreeEntry] = []
            for entry in shared.exported_files:
                blob = await github_client.create_blob(
                    ctx.installation.installation_id,
                    ctx.repository.owner,
                    ctx.repository.name,
                    content_base64=str(entry["content_base64"]),
                    token=write_token,
                )
                tree_entries.append(GitHubTreeEntry(path=str(entry["path"]), sha=blob.sha))

            tree = await github_client.create_tree(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                base_tree_sha=base_commit.tree_sha,
                entries=tree_entries,
                token=write_token,
            )
            safe_title = sanitize_untrusted_text(
                issue_title or f"Issue {issue_number}",
                single_line=True,
                max_line_chars=120,
            )
            commit_msg = f"Fix #{issue_number}: {safe_title}"
            commit = await github_client.create_commit(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                message=commit_msg,
                tree_sha=tree.sha,
                parent_sha=base_sha,
                token=write_token,
            )
        except GitHubClientError as exc:
            raise _map_github_publish_error(
                exc, stage="create_commit", default_reason="PR_CREATE_FAILED"
            ) from exc

        async with ctx.session_factory() as session:
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.id == pr_id).with_for_update()
                )
            ).scalar_one()
            pr_row.commit_sha = commit.sha
            pr_row.tree_sha = tree.sha
            pr_row.publish_state = "COMMIT_CREATED"
            await session.commit()

        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="create_github_commit",
            input_summary={
                "pull_request_id": str(pr_id),
                "commit_sha": commit.sha,
                "tree_sha": tree.sha,
                "blobs_count": len(shared.exported_files),
            },
            status="succeeded",
            duration_ms=duration_ms,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="publish",
            event_type="publish_commit_created",
            payload={
                "pull_request_id": str(pr_id),
                "commit_sha": commit.sha,
                "tree_sha": tree.sha,
            },
        )
        return {"current_stage": "create_commit"}

    async def create_branch_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("create_branch", state)
        started = time.perf_counter()

        async with ctx.session_factory() as session:
            await require_approved_final_review(session, ctx.task_id)
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.task_id == ctx.task_id).with_for_update()
                )
            ).scalar_one()
            if pr_row.publish_state in {"BRANCH_CREATED", "PR_CREATED"}:
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="publish",
                    event_type="publish_branch_reused",
                    payload={
                        "pull_request_id": str(pr_row.id),
                        "branch_name": pr_row.branch_name,
                        "commit_sha": pr_row.commit_sha,
                    },
                )
                return {"current_stage": "create_branch"}
            if not pr_row.commit_sha or not pr_row.tree_sha:
                raise RuntimeError("Missing commit_sha or tree_sha before create_branch")
            pr_id = pr_row.id
            branch_name = pr_row.branch_name
            commit_sha = pr_row.commit_sha
            tree_sha = pr_row.tree_sha
            base_sha = pr_row.base_sha

        adopted = False
        try:
            write_token = await github_client.get_contents_write_token(
                ctx.installation.installation_id,
                repository=ctx.repository.name,
            )
            try:
                await github_client.create_ref(
                    ctx.installation.installation_id,
                    ctx.repository.owner,
                    ctx.repository.name,
                    branch=branch_name,
                    sha=commit_sha,
                    token=write_token,
                )
            except Conflict as exc:
                existing_ref = await github_client.get_ref(
                    ctx.installation.installation_id,
                    ctx.repository.owner,
                    ctx.repository.name,
                    branch_name,
                    token=write_token,
                )
                if existing_ref is None:
                    raise PublishStepError(
                        f"Branch {branch_name!r} conflicted on creation",
                        failure_reason="BRANCH_CONFLICT",
                        stage="create_branch",
                        auto_retryable=False,
                        park_retryable=True,
                    ) from exc
                if existing_ref.object_sha == commit_sha:
                    adopted = True
                else:
                    ref_commit = await github_client.get_commit(
                        ctx.installation.installation_id,
                        ctx.repository.owner,
                        ctx.repository.name,
                        existing_ref.object_sha,
                        token=write_token,
                    )
                    if ref_commit.parents == [base_sha] and ref_commit.tree_sha == tree_sha:
                        commit_sha = ref_commit.sha
                        adopted = True
                    else:
                        raise PublishStepError(
                            f"Branch {branch_name!r} already exists pointing to "
                            f"{existing_ref.object_sha}",
                            failure_reason="BRANCH_CONFLICT",
                            stage="create_branch",
                            auto_retryable=False,
                            park_retryable=True,
                            head_modified_externally=True,
                        ) from exc
        except PublishStepError:
            raise
        except GitHubClientError as exc:
            raise _map_github_publish_error(
                exc, stage="create_branch", default_reason="BRANCH_CONFLICT"
            ) from exc

        async with ctx.session_factory() as session:
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.id == pr_id).with_for_update()
                )
            ).scalar_one()
            pr_row.commit_sha = commit_sha
            pr_row.publish_state = "BRANCH_CREATED"
            await session.commit()

        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="create_github_branch",
            input_summary={
                "pull_request_id": str(pr_id),
                "branch_name": branch_name,
                "commit_sha": commit_sha,
                "adopted": adopted,
            },
            status="succeeded",
            duration_ms=duration_ms,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="publish",
            event_type="publish_branch_created",
            payload={
                "pull_request_id": str(pr_id),
                "branch_name": branch_name,
                "commit_sha": commit_sha,
                "adopted": adopted,
            },
        )
        return {"current_stage": "create_branch"}

    async def create_pr_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("create_pr", state)
        started = time.perf_counter()

        async with ctx.session_factory() as session:
            await require_approved_final_review(session, ctx.task_id)
            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.task_id == ctx.task_id).with_for_update()
                )
            ).scalar_one()
            if pr_row.publish_state == "PR_CREATED" and pr_row.pr_url is not None:
                return {
                    "pull_request_url": pr_row.pr_url,
                    "current_stage": "create_pr",
                }

            plan_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="implementation_plan"
            )
            diff_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="code_diff"
            )
            ver_art = await _load_latest_artifact(
                session, run_id=ctx.run_id, artifact_type="verification_result"
            )
            plan_raw = plan_art.artifact_metadata
            plan = ImplementationPlan.model_validate(plan_raw.get("plan") or plan_raw)
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_art.artifact_metadata)
            ver_result = VerificationResult.model_validate(ver_art.artifact_metadata)
            test_runs = await _load_test_run_claims(
                session, run_id=ctx.run_id, verification=ver_result
            )

            pr_id = pr_row.id
            branch_name = pr_row.branch_name
            base_branch = pr_row.base_branch
            issue_number = task.issue_number
            issue_title = task.issue_title or ""

        cmp_summary = (
            PRCompareSummary(
                status=shared.compare_result.status,
                ahead_by=shared.compare_result.ahead_by,
                behind_by=shared.compare_result.behind_by,
                overlapping_files=shared.overlapping_files,
            )
            if shared.compare_result is not None
            else None
        )
        pr_inputs = PRContentInputs(
            task_id=str(ctx.task_id),
            run_id=str(ctx.run_id),
            issue_number=issue_number,
            issue_title=issue_title,
            plan=plan,
            diff=diff_meta,
            verification=ver_result,
            test_runs=test_runs,
            base_branch=base_branch,
            compare=cmp_summary,
        )
        title = build_pr_title(issue_number, issue_title)
        body = build_pr_body(pr_inputs, max_chars=ctx.settings.PR_BODY_MAX_CHARS)
        verify_pr_claims(
            body,
            PRClaimInputs(
                task_id=str(ctx.task_id),
                run_id=str(ctx.run_id),
                issue_number=issue_number,
                test_runs=test_runs,
                repair_attempts_used=len(ver_result.repair_attempts),
            ),
        )

        adopted = False
        try:
            pr_token = await github_client.get_pull_requests_write_token(
                ctx.installation.installation_id,
                repository=ctx.repository.name,
            )
            existing = await github_client.list_pull_requests_by_head(
                ctx.installation.installation_id,
                ctx.repository.owner,
                ctx.repository.name,
                head_branch=branch_name,
                state="all",
                token=pr_token,
            )
            open_pr = next((p for p in existing if p.state == "open"), None)
            if open_pr is not None:
                gh_pr: GitHubPullRequest = open_pr
                adopted = True
            elif any(p.state == "closed" for p in existing):
                raise PublishStepError(
                    f"A closed pull request already exists for branch {branch_name!r}",
                    failure_reason="PR_EXISTS_CLOSED",
                    stage="create_pr",
                    auto_retryable=False,
                    park_retryable=True,
                )
            else:
                gh_pr = await github_client.create_draft_pull_request(
                    ctx.installation.installation_id,
                    ctx.repository.owner,
                    ctx.repository.name,
                    title=title,
                    body=body,
                    head_branch=branch_name,
                    base_branch=base_branch,
                    token=pr_token,
                )
        except PublishStepError:
            raise
        except GitHubClientError as exc:
            raise _map_github_publish_error(
                exc, stage="create_pr", default_reason="PR_CREATE_FAILED"
            ) from exc

        pr_state_val: Literal["draft", "open", "closed", "merged"] = (
            "merged" if gh_pr.merged else ("draft" if gh_pr.draft else gh_pr.state)
        )
        pr_url_str = str(gh_pr.html_url)

        async with ctx.session_factory() as session:
            pr_row = (
                await session.execute(
                    select(PullRequest).where(PullRequest.id == pr_id).with_for_update()
                )
            ).scalar_one()
            pr_row.pr_number = gh_pr.number
            pr_row.pr_node_id = gh_pr.node_id
            pr_row.pr_url = pr_url_str
            pr_row.pr_state = pr_state_val
            pr_row.publish_state = "PR_CREATED"
            pr_row.failure_reason = None
            pr_row.last_error = None
            await session.commit()

        duration_ms = int((time.perf_counter() - started) * 1000)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="create_github_pr",
            input_summary={
                "pull_request_id": str(pr_id),
                "pr_number": gh_pr.number,
                "pr_node_id": gh_pr.node_id,
                "pr_state": pr_state_val,
                "adopted": adopted,
            },
            status="succeeded",
            duration_ms=duration_ms,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="publish",
            event_type="publish_pr_created",
            payload={
                "pull_request_id": str(pr_id),
                "pr_number": gh_pr.number,
                "pr_node_id": gh_pr.node_id,
                "pr_url": pr_url_str,
                "pr_state": pr_state_val,
                "adopted": adopted,
            },
        )
        return {
            "pull_request_url": pr_url_str,
            "current_stage": "create_pr",
        }

    async def finalize_publish_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_publish_node("finalize_publish", state)
        now = datetime.now(UTC)

        async with ctx.session_factory() as session:
            task = (await session.execute(select(Task).where(Task.id == ctx.task_id))).scalar_one()
            run = (
                await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
            ).scalar_one()
            pr_row = (
                await session.execute(select(PullRequest).where(PullRequest.task_id == ctx.task_id))
            ).scalar_one()
            approval = (
                await session.execute(
                    select(Approval)
                    .where(
                        Approval.run_id == ctx.run_id,
                        Approval.approval_type == "final_review",
                        Approval.decision == "approved",
                    )
                    .order_by(Approval.created_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if approval is not None and approval.applied_at is None:
                approval.applied_at = now

            task.status = TaskStatus.COMPLETED
            task.current_stage = "pr_created"
            task.failure_reason = None
            run.status = TaskStatus.COMPLETED
            if run.completed_at is None:
                run.completed_at = now

            session.add(
                AgentEvent(
                    run_id=ctx.run_id,
                    agent="publish",
                    event_type="task_completed",
                    payload={
                        "task_id": str(ctx.task_id),
                        "pull_request_id": str(pr_row.id),
                        "pr_number": pr_row.pr_number,
                        "pr_url": pr_row.pr_url,
                        "pr_state": pr_row.pr_state,
                    },
                )
            )
            await session.commit()
            pr_url = pr_row.pr_url

        return {
            "pull_request_url": pr_url,
            "current_stage": "pr_created",
        }

    return {
        "pre_publish_checks": pre_publish_checks_node,
        "materialize_files": materialize_files_node,
        "create_commit": create_commit_node,
        "create_branch": create_branch_node,
        "create_pr": create_pr_node,
        "finalize_publish": finalize_publish_node,
    }


async def run_publish_sequence(
    ctx: WorkerExecutionContext,
    state: InvestigationState,
    *,
    github_client: GitHubClient,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_before_node: Callable[[str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Execute the resumable publish sequence with bounded auto-retry and safe parking."""
    work_data = PublishContextData()
    nodes = build_publish_nodes(ctx, github_client=github_client, work_data=work_data)
    ordered_steps = (
        "pre_publish_checks",
        "materialize_files",
        "create_commit",
        "create_branch",
        "create_pr",
        "finalize_publish",
    )
    max_attempts = 1 + max(0, ctx.settings.PR_AUTO_RETRY_ATTEMPTS)
    merged_state: dict[str, Any] = dict(state)

    for attempt in range(max_attempts):
        try:
            for step_name in ordered_steps:
                if on_before_node is not None:
                    await on_before_node(step_name)
                updates = await nodes[step_name](cast(InvestigationState, merged_state))
                merged_state.update(updates)
            return merged_state
        except FinalReviewApprovalGuardError:
            raise
        except PublishStepError as exc:
            if exc.auto_retryable and attempt < max_attempts - 1:
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="publish",
                    event_type="pr_publish_auto_retry",
                    payload={
                        "attempt": attempt + 1,
                        "stage": exc.stage,
                        "failure_reason": exc.failure_reason,
                    },
                )
                await sleep_fn(min(5.0, 0.25 * float(1 << attempt)))
                continue

            if not exc.park_retryable:
                raise

            # Park in CREATING_PR (current_stage='pr_retry_available') keeping publish_state.
            async with ctx.session_factory() as session:
                pr_row = (
                    await session.execute(
                        select(PullRequest)
                        .where(PullRequest.task_id == ctx.task_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if pr_row is not None:
                    pr_row.failure_reason = exc.failure_reason
                    pr_row.last_error = str(exc)[:500]
                    if exc.head_modified_externally:
                        pr_row.head_modified_externally = True
                    publish_state_val = pr_row.publish_state
                    attempts_val = pr_row.attempts
                else:
                    publish_state_val = "PENDING"
                    attempts_val = 0

                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one_or_none()
                approval = (
                    await session.execute(
                        select(Approval)
                        .where(
                            Approval.run_id == ctx.run_id,
                            Approval.approval_type == "final_review",
                            Approval.decision == "approved",
                        )
                        .order_by(Approval.created_at.desc(), Approval.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if approval is not None and approval.applied_at is None:
                    approval.applied_at = datetime.now(UTC)

                if task is not None:
                    task.status = TaskStatus.CREATING_PR
                    task.current_stage = "pr_retry_available"
                    task.failure_reason = exc.failure_reason
                if run is not None:
                    run.status = TaskStatus.CREATING_PR

                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="publish",
                        event_type="pr_publish_parked",
                        payload={
                            "stage": exc.stage,
                            "failure_reason": exc.failure_reason,
                            "publish_state": publish_state_val,
                            "attempts": attempts_val,
                        },
                    )
                )
                await session.commit()

            return {
                **merged_state,
                "current_stage": "pr_retry_available",
                "failure_reason": exc.failure_reason,
            }

    return merged_state
