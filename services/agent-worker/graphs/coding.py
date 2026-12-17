"""Phase 5 LangGraph coding stage nodes (approval-gated, reference-only state)."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.models import AgentEvent, Approval, Artifact, Task, TaskRun, TaskStatus
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    FileEdit,
    GeneratedEditsBatch,
    InvestigationReport,
    PlanArtifactMetadata,
    StaticCheckEntry,
    StaticCheckReport,
    compute_canonical_hash,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from llm.base import LLMRequest
from policies.diff_guard import inspect_and_validate_diff
from policies.edit_validation import approved_scope_paths, validate_edits_before_sandbox
from policies.plan_guard import PlanApprovalGuardError, require_approved_plan
from prompts.coding import (
    PROMPT_VERSION,
    build_coding_system_message,
    build_coding_user_message,
    estimate_coding_request_tokens,
    format_numbered_window,
)
from state.investigation import InvestigationState
from tools.sandbox_client import (
    SandboxClient,
    SandboxClientError,
    SandboxEditFailedError,
    SandboxNotFoundError,
    SandboxScopeViolationError,
    SandboxTimeoutError,
)

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_AST_WINDOW_PADDING = 5


async def _save_coding_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID,
    artifact_type: str,
    name: str,
    metadata: dict[str, Any],
) -> UUID:
    import uuid

    artifact_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            Artifact(
                id=artifact_id,
                run_id=run_id,
                artifact_type=artifact_type,
                storage_key=f"db://task-runs/{run_id}/{name}_{artifact_id}.json",
                artifact_metadata=metadata,
            )
        )
        await session.commit()
    return artifact_id


async def _load_coding_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    artifact_id: str,
) -> dict[str, Any]:
    target_id = UUID(artifact_id)
    async with session_factory() as session:
        artifact = (
            await session.execute(select(Artifact).where(Artifact.id == target_id))
        ).scalar_one_or_none()
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} not found")
    return dict(artifact.artifact_metadata)


def _extract_ast_window_bounds(
    content: str,
    *,
    evidence_lines: list[tuple[int, int]],
    total_lines: int,
) -> tuple[int, int]:
    """Compute bounded AST-aligned line window around relevant symbols/evidence."""
    if total_lines <= 120:
        return 1, max(1, total_lines)

    ranges: list[tuple[int, int]] = []
    try:
        tree = ast.parse(content)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                start = getattr(node, "lineno", None)
                end = getattr(node, "end_lineno", None)
                if isinstance(start, int) and isinstance(end, int):
                    for ev_s, ev_e in evidence_lines:
                        if not (end < ev_s or start > ev_e):
                            ranges.append(
                                (
                                    max(1, start - _AST_WINDOW_PADDING),
                                    min(total_lines, end + _AST_WINDOW_PADDING),
                                )
                            )
    except SyntaxError:
        pass

    if ranges:
        win_start = min(r[0] for r in ranges)
        return win_start, min(win_start + 199, max(r[1] for r in ranges))
    if evidence_lines:
        s = max(1, min(e[0] for e in evidence_lines) - 20)
        e = min(total_lines, max(e[1] for e in evidence_lines) + 40)
        return s, min(s + 199, e)
    return 1, min(total_lines, 150)


def _require_sandbox(ctx: WorkerExecutionContext) -> SandboxClient:
    client = ctx.sandbox_client
    if client is None:
        from worker.runner import WorkerStageError

        raise WorkerStageError(
            "SandboxClient is not configured for coding stage",
            failure_reason="SANDBOX_ERROR",
            stage=ctx.current_stage,
        )
    return client


def map_sandbox_exception(exc: SandboxClientError, *, stage: str) -> Exception:
    """Map SandboxClientError into a WorkerStageError with architecture failure_reason."""
    from worker.runner import WorkerStageError

    if isinstance(exc, SandboxTimeoutError):
        reason = "SANDBOX_TIMEOUT"
    elif isinstance(exc, SandboxScopeViolationError):
        reason = "SCOPE_VIOLATION"
    elif isinstance(exc, SandboxEditFailedError):
        reason = "EDIT_APPLY_FAILED"
    else:
        reason = "SANDBOX_ERROR"
    return WorkerStageError(str(exc), failure_reason=reason, stage=stage)


def build_coding_nodes(
    ctx: WorkerExecutionContext,
) -> dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]]:
    """Construct the Phase 5 coding workflow node functions bound to `ctx`."""
    from worker.runner import WorkerStageError

    async def _enter_coding_node(node_name: str, state: InvestigationState) -> None:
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
                task.status = TaskStatus.CODING
                task.current_stage = node_name
            if run is not None:
                run.status = TaskStatus.CODING
            session.add(
                AgentEvent(
                    run_id=ctx.run_id,
                    agent="worker",
                    event_type="node_transition",
                    payload={
                        "node": node_name,
                        "from_stage": prev_stage,
                        "to_stage": node_name,
                        "status": TaskStatus.CODING.value,
                    },
                )
            )
            await session.commit()

    async def coding_entry_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("coding_entry", state)
        async with ctx.session_factory() as session:
            try:
                approved_artifact = await require_approved_plan(session, ctx.task_id)
            except PlanApprovalGuardError as exc:
                raise WorkerStageError(
                    str(exc),
                    failure_reason="SCOPE_VIOLATION",
                    stage="coding_entry",
                ) from exc

            approval_row = (
                await session.execute(
                    select(Approval)
                    .where(
                        Approval.plan_artifact_id == approved_artifact.id,
                        Approval.approval_type == "plan_approval",
                        Approval.decision == "approved",
                    )
                    .order_by(Approval.created_at.desc(), Approval.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            approval_id_str = (
                str(approval_row.id) if approval_row is not None else state.get("approval_id")
            )

            session.add(
                AgentEvent(
                    run_id=ctx.run_id,
                    agent="coding",
                    event_type="plan_approval_verified",
                    payload={
                        "approval_id": approval_id_str,
                        "plan_artifact_id": str(approved_artifact.id),
                        "plan_version": approved_artifact.artifact_metadata.get("version"),
                        "plan_hash": approved_artifact.artifact_metadata.get("content_hash"),
                    },
                )
            )
            await session.commit()

        return {
            "approval_id": approval_id_str,
            "plan_artifact_id": str(approved_artifact.id),
            "edit_retry_count": int(state.get("edit_retry_count") or 0),
            "current_stage": "coding_entry",
        }

    async def create_sandbox_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("create_sandbox", state)
        sandbox = _require_sandbox(ctx)

        base_sha_raw = str(state.get("commit_sha") or "").strip().lower()
        if not _SHA_RE.fullmatch(base_sha_raw) and state.get("final_report_artifact_id"):
            report_raw = await _load_coding_artifact(
                ctx.session_factory, str(state["final_report_artifact_id"])
            )
            report_obj = InvestigationReport.model_validate(report_raw)
            if report_obj.metadata and report_obj.metadata.commit_sha:
                base_sha_raw = report_obj.metadata.commit_sha.strip().lower()

        if not _SHA_RE.fullmatch(base_sha_raw):
            raise WorkerStageError(
                "Valid 40-char base commit SHA is unavailable in investigation report",
                failure_reason="BASE_COMMIT_UNAVAILABLE",
                stage="create_sandbox",
            )

        # Resume safety: reuse existing active sandbox without creating a second one.
        existing_sbx_id = state.get("sandbox_run_id")
        if state.get("sandbox_active") and existing_sbx_id:
            try:
                existing_meta = await sandbox.get_sandbox(str(existing_sbx_id))
                ctx.active_sandbox_run_id = existing_meta.run_id
                return {
                    "sandbox_run_id": existing_meta.run_id,
                    "sandbox_active": True,
                    "sandbox_branch": existing_meta.branch_name,
                    "sandbox_base_sha": existing_meta.base_sha,
                    "current_stage": "create_sandbox",
                }
            except SandboxNotFoundError:
                pass
            except SandboxClientError as exc:
                raise map_sandbox_exception(exc, stage="create_sandbox") from exc

        try:
            meta = await sandbox.create_sandbox(
                run_id=str(ctx.run_id),
                task_id=str(ctx.task_id),
                installation_id=ctx.installation.installation_id,
                owner=ctx.repository.owner,
                name=ctx.repository.name,
                base_sha=base_sha_raw,
            )
        except SandboxClientError as exc:
            raise map_sandbox_exception(exc, stage="create_sandbox") from exc

        ctx.active_sandbox_run_id = meta.run_id
        await ctx.audit.record_event(
            ctx.run_id,
            agent="coding",
            event_type="sandbox_created",
            payload={
                "sandbox_run_id": meta.run_id,
                "base_commit": meta.base_sha,
                "branch_name": meta.branch_name,
                "image": "agentic-sandbox-python",
                "limits": {
                    "coding_max_files": ctx.settings.CODING_MAX_FILES,
                    "coding_max_edit_chars": ctx.settings.CODING_MAX_EDIT_CHARS,
                    "coding_max_diff_lines": ctx.settings.CODING_MAX_DIFF_LINES,
                },
                "policy_audit": "passed",
            },
        )
        return {
            "sandbox_run_id": meta.run_id,
            "sandbox_active": True,
            "sandbox_branch": meta.branch_name,
            "sandbox_base_sha": meta.base_sha,
            "current_stage": "create_sandbox",
        }

    async def inspect_files_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("inspect_files", state)
        sandbox = _require_sandbox(ctx)
        sandbox_run_id = str(state["sandbox_run_id"])

        plan_raw = await _load_coding_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = PlanArtifactMetadata.model_validate(plan_raw).plan

        evidence_by_path: dict[str, list[tuple[int, int]]] = {}
        if state.get("final_report_artifact_id"):
            report_raw = await _load_coding_artifact(
                ctx.session_factory, str(state["final_report_artifact_id"])
            )
            report = InvestigationReport.model_validate(report_raw)
            for ev in report.evidence:
                evidence_by_path.setdefault(ev.path, []).append((ev.start_line, ev.end_line))

        try:
            listing = await sandbox.list_workspace_files(sandbox_run_id)
        except SandboxClientError as exc:
            raise map_sandbox_exception(exc, stage="inspect_files") from exc

        existing_paths = {f.path for f in listing.files}
        target_paths = approved_scope_paths(plan)[: ctx.settings.CODING_MAX_FILES]

        file_windows: list[dict[str, Any]] = []
        for rel_path in target_paths:
            if rel_path not in existing_paths:
                file_windows.append({"path": rel_path, "exists": False})
                continue
            try:
                head_read = await sandbox.read_workspace_file(
                    sandbox_run_id,
                    relative_path=rel_path,
                    start_line=1,
                    max_lines=200,
                    max_bytes=32_768,
                )
                win_start, win_end = _extract_ast_window_bounds(
                    head_read.content,
                    evidence_lines=evidence_by_path.get(rel_path, []),
                    total_lines=head_read.total_lines,
                )
                if win_start > 1 or win_end > head_read.end_line:
                    focused = await sandbox.read_workspace_file(
                        sandbox_run_id,
                        relative_path=rel_path,
                        start_line=win_start,
                        end_line=win_end,
                        max_lines=200,
                        max_bytes=32_768,
                    )
                    content_text = focused.content
                    actual_start, actual_end = focused.start_line, focused.end_line
                else:
                    content_text = head_read.content
                    actual_start, actual_end = head_read.start_line, head_read.end_line
            except SandboxClientError as exc:
                raise map_sandbox_exception(exc, stage="inspect_files") from exc

            file_windows.append(
                {
                    "path": rel_path,
                    "exists": True,
                    "start_line": actual_start,
                    "end_line": actual_end,
                    "numbered_content": format_numbered_window(
                        content_text, start_line=actual_start
                    ),
                }
            )

        ctx_art_id = await _save_coding_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="inspected_context",
            name="inspected_context",
            metadata={
                "existing_paths": sorted(existing_paths),
                "target_paths": target_paths,
                "file_windows": file_windows,
            },
        )
        return {
            "inspected_context_artifact_id": str(ctx_art_id),
            "current_stage": "inspect_files",
        }

    async def generate_edits_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("generate_edits", state)

        plan_raw = await _load_coding_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = PlanArtifactMetadata.model_validate(plan_raw).plan
        inspected = await _load_coding_artifact(
            ctx.session_factory, str(state["inspected_context_artifact_id"])
        )

        issue_summary = plan.objective
        if state.get("final_report_artifact_id"):
            report_raw = await _load_coding_artifact(
                ctx.session_factory, str(state["final_report_artifact_id"])
            )
            issue_summary = InvestigationReport.model_validate(report_raw).issue_summary

        target_paths: list[str] = list(inspected.get("target_paths") or approved_scope_paths(plan))
        file_windows: list[dict[str, Any]] = list(inspected.get("file_windows") or [])
        feedback = state.get("edit_error_feedback")
        retry_count = int(state.get("edit_retry_count") or 0)

        system_msg = build_coding_system_message(
            min_old_text_chars=ctx.settings.CODING_MIN_OLD_TEXT_CHARS,
            max_replacements_per_file=ctx.settings.CODING_MAX_REPLACEMENTS_PER_FILE,
            max_files=ctx.settings.CODING_MAX_FILES,
        )
        max_out = min(ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS, 2000)

        grouped_user = build_coding_user_message(
            issue_summary=issue_summary,
            plan=plan,
            target_paths=target_paths,
            file_windows=file_windows,
            edit_error_feedback=feedback,
        )
        grouped_tokens = estimate_coding_request_tokens(
            system_message=system_msg,
            user_message=grouped_user,
            max_completion_tokens=max_out,
        )

        collected_edits: list[FileEdit] = []
        summaries: list[str] = []
        llm_calls_delta = 0
        tokens_delta = 0

        if grouped_tokens <= ctx.settings.LLM_MAX_REQUEST_TOKENS:
            resp = await ctx.router.generate(
                LLMRequest(
                    task_id=str(ctx.task_id),
                    run_id=str(ctx.run_id),
                    node=f"generate_edits:{PROMPT_VERSION}",
                    system_message=system_msg,
                    user_message=grouped_user,
                    response_schema=GeneratedEditsBatch,
                    max_output_tokens=max_out,
                    temperature=0.0,
                    reasoning_effort="medium",
                )
            )
            batch = GeneratedEditsBatch.model_validate(resp.parsed)
            collected_edits.extend(batch.edits)
            summaries.append(batch.summary)
            llm_calls_delta += 1
            tokens_delta += resp.usage.total_tokens
        else:
            for single_path in target_paths:
                await ctx.check_cancelled("generate_edits")
                per_file_user = build_coding_user_message(
                    issue_summary=issue_summary,
                    plan=plan,
                    target_paths=[single_path],
                    file_windows=file_windows,
                    edit_error_feedback=feedback,
                )
                est_tokens = estimate_coding_request_tokens(
                    system_message=system_msg,
                    user_message=per_file_user,
                    max_completion_tokens=max_out,
                )
                if est_tokens > ctx.settings.LLM_MAX_REQUEST_TOKENS:
                    raise WorkerStageError(
                        f"Coding prompt for {single_path!r} ({est_tokens} est tokens) "
                        f"exceeds LLM_MAX_REQUEST_TOKENS={ctx.settings.LLM_MAX_REQUEST_TOKENS}",
                        failure_reason="CONTEXT_TOO_LARGE",
                        stage="generate_edits",
                    )
                resp = await ctx.router.generate(
                    LLMRequest(
                        task_id=str(ctx.task_id),
                        run_id=str(ctx.run_id),
                        node=f"generate_edits:{PROMPT_VERSION}",
                        system_message=system_msg,
                        user_message=per_file_user,
                        response_schema=GeneratedEditsBatch,
                        max_output_tokens=max_out,
                        temperature=0.0,
                        reasoning_effort="medium",
                    )
                )
                batch = GeneratedEditsBatch.model_validate(resp.parsed)
                collected_edits.extend(batch.edits)
                summaries.append(batch.summary)
                llm_calls_delta += 1
                tokens_delta += resp.usage.total_tokens

        combined_summary = "; ".join(summaries) or "Generated code edits"
        draft_art_id = await _save_coding_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="code_edits_draft",
            name="code_edits_draft",
            metadata={
                "edits": [e.model_dump(mode="json") for e in collected_edits],
                "summary": combined_summary,
                "retry_count": retry_count,
            },
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="coding",
            event_type="edits_generated",
            payload={
                "artifact_id": str(draft_art_id),
                "file_count": len(collected_edits),
                "paths": [e.path for e in collected_edits],
                "retry_count": retry_count,
            },
        )
        return {
            "candidate_edits_artifact_id": str(draft_art_id),
            "llm_calls": int(state.get("llm_calls") or 0) + llm_calls_delta,
            "tokens_used": int(state.get("tokens_used") or 0) + tokens_delta,
            "current_stage": "generate_edits",
        }

    async def validate_edits_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("validate_edits", state)
        plan_raw = await _load_coding_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = PlanArtifactMetadata.model_validate(plan_raw).plan
        inspected = await _load_coding_artifact(
            ctx.session_factory, str(state["inspected_context_artifact_id"])
        )
        draft = await _load_coding_artifact(
            ctx.session_factory, str(state["candidate_edits_artifact_id"])
        )
        edits = [FileEdit.model_validate(item) for item in (draft.get("edits") or [])]
        existing_paths = set(inspected.get("existing_paths") or [])

        val = validate_edits_before_sandbox(
            edits,
            approved_plan=plan,
            existing_paths=existing_paths,
            max_files=ctx.settings.CODING_MAX_FILES,
            max_replacements_per_file=ctx.settings.CODING_MAX_REPLACEMENTS_PER_FILE,
            max_edit_chars=ctx.settings.CODING_MAX_EDIT_CHARS,
            min_old_text_chars=ctx.settings.CODING_MIN_OLD_TEXT_CHARS,
        )
        if not val.valid:
            raise WorkerStageError(
                "; ".join(val.blocking_errors),
                failure_reason=val.failure_reason or "SCOPE_VIOLATION",
                stage="validate_edits",
            )
        return {"current_stage": "validate_edits"}

    async def apply_edits_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("apply_edits", state)
        sandbox = _require_sandbox(ctx)
        sandbox_run_id = str(state["sandbox_run_id"])
        plan_raw = await _load_coding_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = PlanArtifactMetadata.model_validate(plan_raw).plan
        draft = await _load_coding_artifact(
            ctx.session_factory, str(state["candidate_edits_artifact_id"])
        )
        edits = [FileEdit.model_validate(item) for item in (draft.get("edits") or [])]
        retry_count = int(state.get("edit_retry_count") or 0)

        try:
            res = await sandbox.apply_patch(
                sandbox_run_id,
                edits=edits,
                allowed_paths=approved_scope_paths(plan),
            )
        except SandboxEditFailedError as exc:
            if retry_count == 0:
                feedback = json.dumps(exc.failures, ensure_ascii=False)
                return {
                    "edit_retry_count": 1,
                    "edit_error_feedback": feedback,
                    "current_stage": "apply_edits_retry",
                }
            raise WorkerStageError(
                f"apply_edits failed after 1 regeneration retry: {exc}",
                failure_reason="EDIT_APPLY_FAILED",
                stage="apply_edits",
            ) from exc
        except SandboxClientError as exc:
            raise map_sandbox_exception(exc, stage="apply_edits") from exc

        await ctx.audit.record_event(
            ctx.run_id,
            agent="coding",
            event_type="edits_applied",
            payload={
                "modified_files": res.modified_files,
                "created_files": res.created_files,
                "bytes_written": res.bytes_written,
                "retry_count": retry_count,
            },
        )
        return {
            "edit_error_feedback": None,
            "current_stage": "apply_edits",
        }

    async def inspect_diff_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("inspect_diff", state)
        sandbox = _require_sandbox(ctx)
        sandbox_run_id = str(state["sandbox_run_id"])
        plan_raw = await _load_coding_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = PlanArtifactMetadata.model_validate(plan_raw).plan

        try:
            diff = await sandbox.get_git_diff(sandbox_run_id)
        except SandboxClientError as exc:
            raise map_sandbox_exception(exc, stage="inspect_diff") from exc

        inspection = inspect_and_validate_diff(
            diff,
            approved_plan=plan,
            max_diff_lines=ctx.settings.CODING_MAX_DIFF_LINES,
            max_diff_bytes=ctx.settings.CODING_MAX_DIFF_BYTES,
        )
        if not inspection.valid:
            raise WorkerStageError(
                "; ".join(inspection.blocking_errors),
                failure_reason=inspection.failure_reason or "SCOPE_VIOLATION",
                stage="inspect_diff",
            )

        file_stats = [
            CodeDiffFileStat(
                path=f.path,
                insertions=f.insertions,
                deletions=f.deletions,
                status=f.status,
            )
            for f in diff.files
        ]
        diff_payload: dict[str, Any] = {
            "base_sha": diff.base_sha,
            "branch_name": diff.branch_name,
            "files_changed": diff.files_changed,
            "insertions": diff.insertions,
            "deletions": diff.deletions,
            "files": [stat.model_dump(mode="json") for stat in file_stats],
            "diff_text": diff.diff_text,
            "truncated": diff.truncated,
        }
        diff_hash = compute_canonical_hash(diff_payload)
        diff_meta = CodeDiffArtifactMetadata(
            base_sha=diff.base_sha,
            branch_name=diff.branch_name,
            files_changed=diff.files_changed,
            insertions=diff.insertions,
            deletions=diff.deletions,
            files=file_stats,
            diff_text=diff.diff_text,
            truncated=diff.truncated,
            content_hash=diff_hash,
        )
        diff_art_id = await _save_coding_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="code_diff",
            name="code_diff",
            metadata=diff_meta.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="coding",
            event_type="diff_inspected",
            payload={
                "artifact_id": str(diff_art_id),
                "files_changed": diff.files_changed,
                "insertions": diff.insertions,
                "deletions": diff.deletions,
                "changed_python_files": list(inspection.changed_python_files),
                "content_hash": diff_hash,
            },
        )
        return {
            "code_diff_artifact_id": str(diff_art_id),
            "current_stage": "inspect_diff",
        }

    async def static_checks_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("static_checks", state)
        sandbox = _require_sandbox(ctx)
        sandbox_run_id = str(state["sandbox_run_id"])
        diff_raw = await _load_coding_artifact(
            ctx.session_factory, str(state["code_diff_artifact_id"])
        )
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_raw)
        changed_py = [f.path for f in diff_meta.files if f.path.endswith(".py")]

        checks: list[StaticCheckEntry] = []
        if changed_py:
            targets = " ".join(changed_py)
            commands = [
                f"ruff check {targets}",
                f"ruff format --check {targets}",
                f"python -m compileall -q {targets}",
            ]
            for cmd in commands:
                await ctx.check_cancelled("static_checks")
                try:
                    res = await sandbox.run_allowed_command(sandbox_run_id, command=cmd)
                except SandboxClientError as exc:
                    raise map_sandbox_exception(exc, stage="static_checks") from exc
                checks.append(
                    StaticCheckEntry(
                        command=cmd,
                        exit_code=res.exit_code,
                        stdout=res.stdout,
                        stderr=res.stderr,
                        duration_ms=res.duration_ms,
                        timed_out=res.timed_out,
                        oom_killed=res.oom_killed,
                        truncated=res.truncated,
                    )
                )

        passed = all(c.exit_code == 0 for c in checks)
        report_payload: dict[str, Any] = {
            "passed": passed,
            "checks": [c.model_dump(mode="json") for c in checks],
            "changed_python_files": changed_py,
        }
        report_hash = compute_canonical_hash(report_payload)
        report_meta = StaticCheckReport(
            passed=passed,
            checks=checks,
            changed_python_files=changed_py,
            content_hash=report_hash,
        )
        report_art_id = await _save_coding_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="static_check_report",
            name="static_check_report",
            metadata=report_meta.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="coding",
            event_type="static_checks_completed",
            payload={
                "artifact_id": str(report_art_id),
                "passed": passed,
                "checks_run": len(checks),
                "failed_commands": [c.command for c in checks if c.exit_code != 0],
                "content_hash": report_hash,
            },
        )
        return {
            "static_check_report_artifact_id": str(report_art_id),
            "static_checks_passed": passed,
            "current_stage": "static_checks",
        }

    async def finalize_coding_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_coding_node("finalize_coding", state)
        sandbox = _require_sandbox(ctx)
        sandbox_run_id = state.get("sandbox_run_id")
        try:
            draft_raw = await _load_coding_artifact(
                ctx.session_factory, str(state["candidate_edits_artifact_id"])
            )
            diff_raw = await _load_coding_artifact(
                ctx.session_factory, str(state["code_diff_artifact_id"])
            )
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_raw)
            edits = [FileEdit.model_validate(item) for item in (draft_raw.get("edits") or [])]

            modified_files = [e.path for e in edits if e.operation == "modify"]
            created_files = [e.path for e in edits if e.operation == "create"]
            edits_summary = str(draft_raw.get("summary") or "")
            bytes_written = sum(
                len(e.content or "")
                if e.operation == "create"
                else sum(len(r.new_text) for r in (e.replacements or []))
                for e in edits
            )
            retry_count = int(state.get("edit_retry_count") or 0)
            edits_payload: dict[str, Any] = {
                "edits": [e.model_dump(mode="json") for e in edits],
                "summary": edits_summary,
                "modified_files": modified_files,
                "created_files": created_files,
                "bytes_written": bytes_written,
                "retry_count": retry_count,
            }
            edits_hash = compute_canonical_hash(edits_payload)
            edits_meta = CodeEditsArtifactMetadata(
                edits=edits,
                summary=edits_summary,
                modified_files=modified_files,
                created_files=created_files,
                bytes_written=bytes_written,
                retry_count=retry_count,
                content_hash=edits_hash,
            )
            edits_art_id = await _save_coding_artifact(
                ctx.session_factory,
                run_id=ctx.run_id,
                artifact_type="code_edits",
                name="code_edits",
                metadata=edits_meta.model_dump(mode="json"),
            )

            async with ctx.session_factory() as session:
                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one()
                task.status = TaskStatus.CODING
                task.current_stage = "coding_complete"
                run.status = TaskStatus.CODING
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="coding",
                        event_type="coding_completed",
                        payload={
                            "code_edits_artifact_id": str(edits_art_id),
                            "code_diff_artifact_id": state.get("code_diff_artifact_id"),
                            "static_check_report_artifact_id": state.get(
                                "static_check_report_artifact_id"
                            ),
                            "static_checks_passed": state.get("static_checks_passed"),
                            "files_changed": diff_meta.files_changed,
                        },
                    )
                )
                await session.commit()

            return {
                "code_edits_artifact_id": str(edits_art_id),
                "current_stage": "coding_complete",
                "sandbox_active": False,
            }
        finally:
            if sandbox_run_id:
                try:
                    destroyed = await sandbox.destroy_sandbox(sandbox_run_id)
                except Exception:
                    destroyed = False
                ctx.active_sandbox_run_id = None
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="coding",
                    event_type="sandbox_destroyed",
                    payload={
                        "sandbox_run_id": sandbox_run_id,
                        "destroyed": destroyed,
                        "cleanup": "finalize_coding",
                    },
                )

    return {
        "coding_entry": coding_entry_node,
        "create_sandbox": create_sandbox_node,
        "inspect_files": inspect_files_node,
        "generate_edits": generate_edits_node,
        "validate_edits": validate_edits_node,
        "apply_edits": apply_edits_node,
        "inspect_diff": inspect_diff_node,
        "static_checks": static_checks_node,
        "finalize_coding": finalize_coding_node,
    }
