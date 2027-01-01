"""Phase 6 Stage B LangGraph nodes: bounded repair loop, diff review, and final outcome."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

from app.models import AgentEvent, Artifact, Task, TaskRun, TaskStatus
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    GeneratedEditsBatch,
    ImplementationPlan,
    compute_canonical_hash,
)
from shared_schemas.review import (
    DeterministicPreChecks,
    RepairAttemptRecord,
    ReviewReport,
    VerificationResult,
)
from shared_schemas.testing import TestRunResult
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from llm.base import LLMRequest
from policies.diff_guard import inspect_and_validate_diff
from policies.edit_validation import approved_scope_paths, validate_edits_before_sandbox
from policies.repair_policy import compute_failure_signature, decide_repair_action
from policies.review_policy import (
    compute_deterministic_prechecks,
    compute_final_outcome,
    trim_diff_for_budget,
    verify_review_report,
)
from policies.test_classifier import apply_flaky_rerun, compare_with_baseline
from prompts.repair import (
    build_repair_system_message,
    build_repair_user_message,
)
from prompts.review import (
    build_review_system_message,
    build_review_user_message,
)
from state.investigation import InvestigationState
from tools.sandbox_client import SandboxClient, SandboxClientError
from tools.sandbox_recovery import ensure_sandbox

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext


async def _save_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    artifact_type: str,
    name: str,
    metadata: dict[str, Any],
) -> uuid.UUID:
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


async def _load_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    artifact_id: str,
) -> dict[str, Any]:
    target_id = uuid.UUID(artifact_id)
    async with session_factory() as session:
        artifact = (
            await session.execute(select(Artifact).where(Artifact.id == target_id))
        ).scalar_one_or_none()
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} not found")
    return dict(artifact.artifact_metadata)


def _require_sandbox(ctx: WorkerExecutionContext) -> SandboxClient:
    client = ctx.sandbox_client
    if client is None:
        from worker.runner import WorkerStageError

        raise WorkerStageError(
            "SandboxClient is not configured for verification stage",
            failure_reason="SANDBOX_ERROR",
            stage=ctx.current_stage,
        )
    return client


def _map_sandbox_err(exc: SandboxClientError, *, stage: str) -> Exception:
    from graphs.coding import map_sandbox_exception

    if exc.error_code == "SANDBOX_STATE_MISMATCH":
        from worker.runner import WorkerStageError

        return WorkerStageError(str(exc), failure_reason="SANDBOX_STATE_MISMATCH", stage=stage)
    return map_sandbox_exception(exc, stage=stage)


def build_verification_nodes(
    ctx: WorkerExecutionContext,
) -> dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]]:
    """Construct Phase 6 Stage B repair, review, and verification nodes bound to `ctx`."""
    from worker.runner import WorkerStageError

    async def _enter_node(
        node_name: str,
        state: InvestigationState,
        *,
        status: TaskStatus,
    ) -> None:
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
                task.status = status
                task.current_stage = node_name
            if run is not None:
                run.status = status
            session.add(
                AgentEvent(
                    run_id=ctx.run_id,
                    agent="verification",
                    event_type="node_transition",
                    payload={
                        "node": node_name,
                        "from_stage": prev_stage,
                        "to_stage": node_name,
                        "status": status.value,
                    },
                )
            )
            await session.commit()

    async def _load_plan(state: InvestigationState) -> ImplementationPlan:
        raw = await _load_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        return ImplementationPlan.model_validate(raw.get("plan") or raw)

    async def _load_effective_relevant_and_broad(
        state: InvestigationState,
        plan: ImplementationPlan,
    ) -> tuple[TestRunResult, TestRunResult | None]:
        created_test_files = [t.path for t in plan.tests if t.action == "add"]
        baseline: TestRunResult | None = None
        if state.get("baseline_test_artifact_id"):
            baseline = TestRunResult.model_validate(
                await _load_artifact(ctx.session_factory, str(state["baseline_test_artifact_id"]))
            )
        relevant = TestRunResult.model_validate(
            await _load_artifact(ctx.session_factory, str(state["relevant_test_artifact_id"]))
        )
        if state.get("rerun_test_artifact_id"):
            rerun_res = TestRunResult.model_validate(
                await _load_artifact(ctx.session_factory, str(state["rerun_test_artifact_id"]))
            )
            relevant = apply_flaky_rerun(relevant, rerun_res)
        relevant = compare_with_baseline(
            relevant,
            baseline,
            created_test_files=created_test_files,
        )

        broad: TestRunResult | None = None
        if state.get("broad_test_artifact_id"):
            broad = TestRunResult.model_validate(
                await _load_artifact(ctx.session_factory, str(state["broad_test_artifact_id"]))
            )
            broad = compare_with_baseline(
                broad,
                baseline,
                created_test_files=created_test_files,
            )
        return relevant, broad

    async def repair_decision_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("repair_decision", state, status=TaskStatus.TESTING)
        plan = await _load_plan(state)
        relevant, broad = await _load_effective_relevant_and_broad(state, plan)
        repair_attempts = int(state.get("repair_attempts") or 0)
        history_ids = list(state.get("repair_history_artifact_ids") or [])

        prev_sig: str | None = None
        prev_count: int | None = None
        if history_ids:
            last_hist = await _load_artifact(ctx.session_factory, history_ids[-1])
            prev_sig = cast(str | None, last_hist.get("failures_before_signature"))
            raw_prev_cnt = last_hist.get("failures_before")
            if isinstance(raw_prev_cnt, int):
                prev_count = raw_prev_cnt

        budget_remaining = ctx.router.budget.remaining_tokens(str(ctx.task_id))
        decision = decide_repair_action(
            relevant,
            approved_scope=set(approved_scope_paths(plan)),
            repair_attempts=repair_attempts,
            max_attempts=ctx.settings.REPAIR_MAX_ATTEMPTS,
            previous_failure_signature=prev_sig,
            previous_failure_count=prev_count,
            budget_remaining=budget_remaining,
            broad_result=broad,
        )

        if decision.action == "repair":
            return {
                "repair_decision_action": "repair",
                "verification_reasons": [],
                "current_stage": "repair_decision",
            }
        if decision.action == "proceed_to_review":
            reasons = (
                [decision.reason] if decision.reason in {"flaky_only", "pre_existing_only"} else []
            )
            return {
                "repair_decision_action": "review",
                "verification_reasons": reasons,
                "current_stage": "repair_decision",
            }
        return {
            "repair_decision_action": "finalize_verification",
            "verification_reasons": [decision.reason or "REPAIR_STOPPED"],
            "current_stage": "repair_decision",
        }

    async def repair_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("repair", state, status=TaskStatus.CODING)
        sandbox = _require_sandbox(ctx)
        plan = await _load_plan(state)
        relevant, broad = await _load_effective_relevant_and_broad(state, plan)

        attempt = int(state.get("repair_attempts") or 0) + 1
        sandbox_run_id = str(state["sandbox_run_id"])
        base_sha = str(state.get("sandbox_base_sha") or state.get("commit_sha") or "")
        allowed_paths = approved_scope_paths(plan)
        combined_failures = [
            f for f in relevant.failures if not f.flaky and f.origin != "pre_existing"
        ]
        if broad is not None:
            combined_failures.extend(
                f for f in broad.failures if not f.flaky and f.origin != "pre_existing"
            )
        seen_failure_keys: set[str] = set()
        failures_before_list = []
        for failure in combined_failures:
            if failure.test_id not in seen_failure_keys:
                seen_failure_keys.add(failure.test_id)
                failures_before_list.append(failure)
        failures_before_count = len(failures_before_list)
        failures_before_sig = compute_failure_signature(failures_before_list)
        started_t = time.monotonic()

        await ctx.audit.record_event(
            ctx.run_id,
            agent="repair",
            event_type="repair_attempt_started",
            payload={
                "attempt": attempt,
                "failures_before": failures_before_count,
                "failing_test_ids": [f.test_id for f in failures_before_list],
            },
        )

        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=allowed_paths,
            )
            current_diff = await sandbox.get_git_diff(sandbox_run_id)
            file_windows: dict[str, str] = {}
            for path in allowed_paths[:4]:
                try:
                    rf = await sandbox.read_workspace_file(
                        sandbox_run_id,
                        relative_path=path,
                        start_line=1,
                        max_lines=120,
                        max_bytes=8192,
                    )
                    file_windows[path] = rf.content
                except SandboxClientError:
                    continue
        except SandboxClientError as exc:
            raise _map_sandbox_err(exc, stage="repair") from exc

        user_msg = build_repair_user_message(
            attempt=attempt,
            max_attempts=ctx.settings.REPAIR_MAX_ATTEMPTS,
            plan=plan,
            failures=failures_before_list,
            diff_text=current_diff.diff_text,
            file_windows=file_windows,
        )
        req = LLMRequest(
            task_id=str(ctx.task_id),
            run_id=str(ctx.run_id),
            node="repair",
            system_message=build_repair_system_message(),
            user_message=user_msg,
            response_schema=GeneratedEditsBatch,
            reasoning_effort="medium",
            max_output_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
        )
        llm_resp = await ctx.router.generate(req)
        batch = GeneratedEditsBatch.model_validate(llm_resp.parsed)

        validation = validate_edits_before_sandbox(
            batch.edits,
            approved_plan=plan,
            max_files=ctx.settings.CODING_MAX_FILES,
            max_replacements_per_file=ctx.settings.CODING_MAX_REPLACEMENTS_PER_FILE,
            max_edit_chars=ctx.settings.CODING_MAX_EDIT_CHARS,
            min_old_text_chars=ctx.settings.CODING_MIN_OLD_TEXT_CHARS,
        )
        if not validation.valid:
            # Never apply out-of-scope edits; escalate to human review.
            failure_label = (
                "REPAIR_OUT_OF_SCOPE"
                if validation.failure_reason is None
                or validation.failure_reason == "SCOPE_VIOLATION"
                else validation.failure_reason
            )
            duration_s = round(time.monotonic() - started_t, 3)
            rec = RepairAttemptRecord(
                attempt=attempt,
                failures_before=failures_before_count,
                failures_after=failures_before_count,
                tokens_used=llm_resp.usage.total_tokens,
                llm_calls=1,
                duration_s=duration_s,
                result=failure_label,
            )
            hist_art_id = await _save_artifact(
                ctx.session_factory,
                run_id=ctx.run_id,
                artifact_type="repair_attempt",
                name=f"repair_attempt_{attempt}",
                metadata={
                    **rec.model_dump(mode="json"),
                    "failures_before_signature": failures_before_sig,
                    "blocking_errors": validation.blocking_errors,
                },
            )
            await ctx.audit.record_event(
                ctx.run_id,
                agent="repair",
                event_type="repair_attempt_finished",
                payload=rec.model_dump(mode="json"),
            )
            return {
                "repair_attempts": attempt,
                "repair_history_artifact_ids": [
                    *(state.get("repair_history_artifact_ids") or []),
                    str(hist_art_id),
                ],
                "repair_decision_action": "finalize_verification",
                "verification_reasons": [failure_label],
                "current_stage": "repair",
            }

        try:
            await sandbox.apply_patch(
                sandbox_run_id,
                edits=batch.edits,
                allowed_paths=allowed_paths,
            )
            new_diff = await sandbox.get_git_diff(sandbox_run_id)
        except SandboxClientError as exc:
            raise _map_sandbox_err(exc, stage="repair") from exc

        diff_check = inspect_and_validate_diff(
            new_diff,
            approved_plan=plan,
            max_diff_lines=ctx.settings.CODING_MAX_DIFF_LINES,
            max_diff_bytes=ctx.settings.CODING_MAX_DIFF_BYTES,
        )
        if not diff_check.valid:
            raise WorkerStageError(
                "; ".join(diff_check.blocking_errors),
                failure_reason=diff_check.failure_reason or "DIFF_INVALID",
                stage="repair",
            )

        modified_files = [e.path for e in batch.edits if e.operation == "modify"]
        created_files = [e.path for e in batch.edits if e.operation == "create"]
        bytes_written = sum(
            len(e.content or "")
            if e.operation == "create"
            else sum(len(r.new_text) for r in (e.replacements or []))
            for e in batch.edits
        )
        edits_payload: dict[str, Any] = {
            "edits": [e.model_dump(mode="json") for e in batch.edits],
            "summary": batch.summary,
            "modified_files": modified_files,
            "created_files": created_files,
            "bytes_written": bytes_written,
            "retry_count": attempt,
        }
        edits_meta = CodeEditsArtifactMetadata(
            edits=batch.edits,
            summary=batch.summary,
            modified_files=modified_files,
            created_files=created_files,
            bytes_written=bytes_written,
            retry_count=attempt,
            content_hash=compute_canonical_hash(edits_payload),
        )
        edits_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="code_edits",
            name=f"code_edits_repair_{attempt}",
            metadata=edits_meta.model_dump(mode="json"),
        )

        file_stats = [
            CodeDiffFileStat(
                path=f.path,
                insertions=f.insertions,
                deletions=f.deletions,
                status=f.status,
            )
            for f in new_diff.files
        ]
        diff_payload: dict[str, Any] = {
            "base_sha": new_diff.base_sha,
            "branch_name": new_diff.branch_name,
            "files_changed": new_diff.files_changed,
            "insertions": new_diff.insertions,
            "deletions": new_diff.deletions,
            "files": [s.model_dump(mode="json") for s in file_stats],
            "diff_text": new_diff.diff_text,
            "truncated": new_diff.truncated,
        }
        diff_meta = CodeDiffArtifactMetadata(
            base_sha=new_diff.base_sha,
            branch_name=new_diff.branch_name,
            files_changed=new_diff.files_changed,
            insertions=new_diff.insertions,
            deletions=new_diff.deletions,
            files=file_stats,
            diff_text=new_diff.diff_text,
            truncated=new_diff.truncated,
            content_hash=compute_canonical_hash(diff_payload),
        )
        diff_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="code_diff",
            name=f"code_diff_repair_{attempt}",
            metadata=diff_meta.model_dump(mode="json"),
        )

        changed_py = [f.path for f in new_diff.files if f.path.endswith(".py")]
        if changed_py:
            targets = " ".join(changed_py)
            for cmd in (
                f"ruff check {targets}",
                f"ruff format --check {targets}",
                f"python -m compileall -q {targets}",
            ):
                await ctx.check_cancelled("repair")
                try:
                    await sandbox.run_allowed_command(sandbox_run_id, command=cmd)
                except SandboxClientError as exc:
                    raise _map_sandbox_err(exc, stage="repair") from exc

        failures_after_count = failures_before_count
        if failures_before_list:
            try:
                rerun_raw = await sandbox.run_tests(
                    sandbox_run_id,
                    scope=allowed_paths,
                    mode="rerun_failed",
                    test_ids=[f.test_id for f in failures_before_list],
                )
                failures_after_count = (
                    0 if rerun_raw.exit_code == 0 else max(len(rerun_raw.failures), 1)
                )
                await _save_artifact(
                    ctx.session_factory,
                    run_id=ctx.run_id,
                    artifact_type="test_run",
                    name=f"test_run_repair_rerun_{attempt}",
                    metadata={
                        "phase": "rerun",
                        "command": rerun_raw.command,
                        "exit_code": rerun_raw.exit_code,
                        "duration_s": rerun_raw.duration_s,
                        "counts": rerun_raw.counts.model_dump(mode="json"),
                        "failures": [f.model_dump(mode="json") for f in rerun_raw.failures],
                        "classification": "passed" if rerun_raw.exit_code == 0 else "code_failure",
                        "flaky": False,
                        "output_truncated": rerun_raw.output_truncated,
                        "truncated_failures_count": rerun_raw.truncated_failures_count,
                    },
                )
            except SandboxClientError as exc:
                raise _map_sandbox_err(exc, stage="repair") from exc

        duration_s = round(time.monotonic() - started_t, 3)
        rec = RepairAttemptRecord(
            attempt=attempt,
            code_edits_artifact_id=str(edits_art_id),
            code_diff_artifact_id=str(diff_art_id),
            failures_before=failures_before_count,
            failures_after=failures_after_count,
            tokens_used=llm_resp.usage.total_tokens,
            llm_calls=1,
            duration_s=duration_s,
            result="applied",
        )
        hist_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="repair_attempt",
            name=f"repair_attempt_{attempt}",
            metadata={
                **rec.model_dump(mode="json"),
                "failures_before_signature": failures_before_sig,
            },
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="repair",
            event_type="repair_attempt_finished",
            payload=rec.model_dump(mode="json"),
        )
        return {
            "code_edits_artifact_id": str(edits_art_id),
            "code_diff_artifact_id": str(diff_art_id),
            "repair_attempts": attempt,
            "repair_history_artifact_ids": [
                *(state.get("repair_history_artifact_ids") or []),
                str(hist_art_id),
            ],
            "repair_decision_action": "rerun",
            "current_stage": "repair",
        }

    async def review_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("review", state, status=TaskStatus.REVIEWING)
        sandbox = _require_sandbox(ctx)
        plan = await _load_plan(state)
        relevant, broad = await _load_effective_relevant_and_broad(state, plan)
        sandbox_run_id = str(state["sandbox_run_id"])
        base_sha = str(state.get("sandbox_base_sha") or state.get("commit_sha") or "")

        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=approved_scope_paths(plan),
            )
            diff = await sandbox.get_git_diff(sandbox_run_id)
        except SandboxClientError as exc:
            raise _map_sandbox_err(exc, stage="review") from exc

        pre_checks = compute_deterministic_prechecks(diff, approved_plan=plan)
        if pre_checks.secret_hits:
            raise WorkerStageError(
                f"Secret detected in diff: {pre_checks.secret_hits[0]}",
                failure_reason="SECRET_DETECTED",
                stage="review",
            )

        # Trim diff deterministically to stay within LLM_MAX_REQUEST_TOKENS (~4 chars/token).
        max_prompt_chars = max(2000, (ctx.settings.LLM_MAX_REQUEST_TOKENS - 2500) * 3)
        trimmed_diff, diff_trimmed = trim_diff_for_budget(
            diff.diff_text, max_chars=max_prompt_chars
        )
        review_incomplete = diff_trimmed or diff.truncated

        test_summary = {
            "relevant": {
                "classification": relevant.classification,
                "counts": relevant.counts.model_dump(mode="json"),
                "flaky": relevant.flaky,
            },
            "broad": {
                "classification": broad.classification,
                "counts": broad.counts.model_dump(mode="json"),
            }
            if broad is not None
            else None,
        }
        req = LLMRequest(
            task_id=str(ctx.task_id),
            run_id=str(ctx.run_id),
            node="review",
            system_message=build_review_system_message(),
            user_message=build_review_user_message(
                plan=plan,
                pre_checks=pre_checks,
                test_summary=test_summary,
                trimmed_diff=trimmed_diff,
                review_incomplete=review_incomplete,
            ),
            response_schema=ReviewReport,
            reasoning_effort="medium",
            max_output_tokens=ctx.settings.LLM_PRIMARY_MAX_COMPLETION_TOKENS,
        )
        llm_resp = await ctx.router.generate(req)
        raw_report = ReviewReport.model_validate(llm_resp.parsed)
        if review_incomplete and not raw_report.review_incomplete:
            raw_report = raw_report.model_copy(update={"review_incomplete": True})

        rev_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="review_report",
            name="review_report_raw",
            metadata={
                "report": raw_report.model_dump(mode="json"),
                "pre_checks": pre_checks.model_dump(mode="json"),
                "diff_text": diff.diff_text,
                "diff_files": [f.path for f in diff.files],
                "review_incomplete": review_incomplete,
            },
        )
        return {
            "review_report_artifact_id": str(rev_art_id),
            "current_stage": "review",
        }

    async def verify_review_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("verify_review", state, status=TaskStatus.REVIEWING)
        plan = await _load_plan(state)
        relevant, broad = await _load_effective_relevant_and_broad(state, plan)
        rev_raw = await _load_artifact(ctx.session_factory, str(state["review_report_artifact_id"]))
        raw_report = ReviewReport.model_validate(rev_raw["report"])
        diff_text = str(rev_raw.get("diff_text") or "")
        diff_files = [str(p) for p in (rev_raw.get("diff_files") or [])]
        review_incomplete = bool(rev_raw.get("review_incomplete"))

        known_test_ids: set[str] = (
            {t.path for t in plan.tests if t.path}
            | {f.test_id for f in relevant.failures}
            | ({f.test_id for f in broad.failures} if broad is not None else set())
        )

        verified_report = verify_review_report(
            raw_report,
            diff_text=diff_text,
            diff_files=diff_files,
            known_test_ids=known_test_ids,
            review_incomplete=review_incomplete,
        )
        verified_art_id = await _save_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="review_report",
            name="review_report_verified",
            metadata={
                **rev_raw,
                "report": verified_report.model_dump(mode="json"),
            },
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="review",
            event_type="review_verified",
            payload={
                "artifact_id": str(verified_art_id),
                "matches_plan": verified_report.matches_plan,
                "review_incomplete": verified_report.review_incomplete,
                "covers_reported_behavior": verified_report.test_coverage.covers_reported_behavior,
            },
        )
        return {
            "review_report_artifact_id": str(verified_art_id),
            "current_stage": "verify_review",
        }

    async def finalize_verification_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_node("finalize_verification", state, status=TaskStatus.REVIEWING)
        sandbox = ctx.sandbox_client
        sandbox_run_id = state.get("sandbox_run_id") or ctx.active_sandbox_run_id
        try:
            plan = await _load_plan(state)
            relevant, broad = await _load_effective_relevant_and_broad(state, plan)
            diff_raw = await _load_artifact(
                ctx.session_factory, str(state["code_diff_artifact_id"])
            )
            diff_meta = CodeDiffArtifactMetadata.model_validate(diff_raw)

            pre_checks = DeterministicPreChecks(
                files_changed=diff_meta.files_changed,
                insertions=diff_meta.insertions,
                deletions=diff_meta.deletions,
            )
            verified_report: ReviewReport | None = None
            if state.get("review_report_artifact_id"):
                rev_raw = await _load_artifact(
                    ctx.session_factory, str(state["review_report_artifact_id"])
                )
                verified_report = ReviewReport.model_validate(rev_raw["report"])
                pre_checks = DeterministicPreChecks.model_validate(rev_raw["pre_checks"])

            repair_records: list[RepairAttemptRecord] = []
            for hid in state.get("repair_history_artifact_ids") or []:
                hraw = await _load_artifact(ctx.session_factory, hid)
                repair_records.append(
                    RepairAttemptRecord.model_validate(
                        {k: hraw[k] for k in RepairAttemptRecord.model_fields if k in hraw}
                    )
                )

            existing_reasons = list(state.get("verification_reasons") or [])
            stop_reason = existing_reasons[0] if existing_reasons else None
            if state.get("review_report_artifact_id"):
                outcome, reasons = compute_final_outcome(
                    relevant_result=relevant,
                    broad_result=broad,
                    review_report=verified_report,
                    pre_checks=pre_checks,
                    repair_stop_reason=stop_reason,
                )
            else:
                outcome = "needs_human_review"
                reasons = existing_reasons or ["REPAIR_STOPPED"]

            test_runs_payload: list[dict[str, Any]] = [relevant.model_dump(mode="json")]
            if broad is not None:
                test_runs_payload.append(broad.model_dump(mode="json"))

            base_sha = str(
                state.get("sandbox_base_sha") or state.get("commit_sha") or diff_meta.base_sha
            )
            ver_result = VerificationResult(
                outcome=outcome,
                reasons=reasons,
                test_runs=test_runs_payload,
                repair_attempts=repair_records,
                review_report=verified_report,
                pre_checks=pre_checks,
                base_sha=base_sha,
                diff_hash=diff_meta.content_hash,
            )
            ver_hash = compute_canonical_hash(ver_result)
            ver_art_id = await _save_artifact(
                ctx.session_factory,
                run_id=ctx.run_id,
                artifact_type="verification_result",
                name="verification_result",
                metadata=ver_result.model_dump(mode="json"),
            )

            async with ctx.session_factory() as session:
                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one_or_none()
                if task is not None:
                    task.status = TaskStatus.AWAITING_HUMAN_REVIEW
                    task.current_stage = outcome
                if run is not None:
                    run.status = TaskStatus.AWAITING_HUMAN_REVIEW
                session.add(
                    AgentEvent(
                        run_id=ctx.run_id,
                        agent="verification",
                        event_type="verification_completed",
                        payload={
                            "artifact_id": str(ver_art_id),
                            "outcome": outcome,
                            "reasons": reasons,
                            "repair_attempts": len(repair_records),
                            "diff_hash": diff_meta.content_hash,
                        },
                    )
                )
                await session.commit()

            return {
                "verification_result_artifact_id": str(ver_art_id),
                "verification_result_hash": ver_hash,
                "verification_outcome": outcome,
                "verification_reasons": reasons,
                "sandbox_active": False,
                "current_stage": outcome,
            }
        finally:
            if sandbox is not None and sandbox_run_id:
                try:
                    destroyed = await sandbox.destroy_sandbox(str(sandbox_run_id))
                except Exception:
                    destroyed = False
                ctx.active_sandbox_run_id = None
                await ctx.audit.record_event(
                    ctx.run_id,
                    agent="verification",
                    event_type="sandbox_destroyed",
                    payload={
                        "sandbox_run_id": str(sandbox_run_id),
                        "destroyed": destroyed,
                        "cleanup": "finalize_verification",
                    },
                )

    return cast(
        dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]],
        {
            "repair_decision": repair_decision_node,
            "repair": repair_node,
            "review": review_node,
            "verify_review": verify_review_node,
            "finalize_verification": finalize_verification_node,
        },
    )
