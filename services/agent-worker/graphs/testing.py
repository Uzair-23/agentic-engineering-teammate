"""Phase 6 Stage A LangGraph testing nodes (reference-only state, deterministic)."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, cast

from app.models import AgentEvent, Artifact, Task, TaskRun, TaskStatus
from repo_tools.cache import RepositoryToolCache
from shared_schemas import CodeDiffArtifactMetadata, ImplementationPlan
from shared_schemas.testing import TestRunResult
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from policies.edit_validation import approved_scope_paths
from policies.test_classifier import (
    apply_flaky_rerun,
    classify_test_run,
    compare_with_baseline,
)
from policies.test_selection import (
    SelectedTestsInfo,
    TestSetupInfo,
    detect_test_setup,
    select_tests,
    should_run_broad_suite,
)
from policies.test_verification import (
    compute_test_set_cache_key,
    load_cached_baseline,
    save_cached_baseline,
)
from state.investigation import InvestigationState
from tools.sandbox_client import SandboxClient, SandboxClientError
from tools.sandbox_recovery import ensure_sandbox

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext


async def _save_testing_artifact(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID_TYPE,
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


UUID_TYPE = uuid.UUID


async def _load_testing_artifact(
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
            "SandboxClient is not configured for testing stage",
            failure_reason="SANDBOX_ERROR",
            stage=ctx.current_stage,
        )
    return client


def _map_testing_sandbox_error(exc: SandboxClientError, *, stage: str) -> Exception:
    from graphs.coding import map_sandbox_exception

    if exc.error_code == "SANDBOX_STATE_MISMATCH":
        from worker.runner import WorkerStageError

        return WorkerStageError(str(exc), failure_reason="SANDBOX_STATE_MISMATCH", stage=stage)
    return map_sandbox_exception(exc, stage=stage)


def _extract_repo_top_level_packages(file_inventory: list[str]) -> set[str]:
    packages: set[str] = set()
    for raw in file_inventory:
        norm = raw.strip().lstrip("./")
        if not norm.endswith(".py"):
            continue
        parts = norm.split("/")
        if parts[0] == "src" and len(parts) >= 2:
            packages.add(parts[1].removesuffix(".py"))
        elif parts[0] not in {"tests", "test", "scripts"}:
            packages.add(parts[0].removesuffix(".py"))
    return {p for p in packages if p}


def build_testing_nodes(
    ctx: WorkerExecutionContext,
    *,
    tool_cache: RepositoryToolCache | None = None,
    include_repair_and_review: bool = False,
) -> dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]]:
    """Construct the Phase 6 Stage A testing workflow node functions bound to `ctx`."""
    from worker.runner import WorkerStageError

    async def _enter_testing_node(
        node_name: str,
        state: InvestigationState,
        *,
        status: TaskStatus = TaskStatus.TESTING,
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
                    agent="testing",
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

    async def _load_plan_and_inventory(
        state: InvestigationState,
    ) -> tuple[ImplementationPlan, list[str], list[str], str]:
        plan_raw = await _load_testing_artifact(ctx.session_factory, str(state["plan_artifact_id"]))
        plan = ImplementationPlan.model_validate(plan_raw.get("plan") or plan_raw)

        diff_raw = await _load_testing_artifact(
            ctx.session_factory, str(state["code_diff_artifact_id"])
        )
        diff_meta = CodeDiffArtifactMetadata.model_validate(diff_raw)
        changed_files = [f.path for f in diff_meta.files]

        file_inventory: list[str] = []
        disc_id = state.get("discovered_files_artifact_id")
        if disc_id:
            disc_raw = await _load_testing_artifact(ctx.session_factory, str(disc_id))
            raw_files = (
                disc_raw.get("files")
                or disc_raw.get("inventory")
                or disc_raw.get("candidates")
                or []
            )
            for entry in raw_files:
                if isinstance(entry, str):
                    file_inventory.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    file_inventory.append(entry["path"])

        base_sha = str(
            state.get("sandbox_base_sha") or state.get("commit_sha") or diff_meta.base_sha
        )
        return plan, changed_files, file_inventory, base_sha

    async def detect_test_setup_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("detect_test_setup", state)
        recon_raw: dict[str, Any] = {}
        recon_id = state.get("repo_recon_artifact_id")
        if recon_id:
            recon_raw = await _load_testing_artifact(ctx.session_factory, str(recon_id))

        _, _, file_inventory, _ = await _load_plan_and_inventory(state)
        try:
            setup_info = detect_test_setup(
                recon_raw,
                file_inventory,
                dependency_install_enabled=ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
            )
        except ValueError as exc:
            raise WorkerStageError(
                str(exc),
                failure_reason="UNSUPPORTED_TEST_FRAMEWORK",
                stage="detect_test_setup",
            ) from exc

        setup_art_id = await _save_testing_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="test_setup",
            name="test_setup",
            metadata=setup_info.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="testing",
            event_type="test_setup_detected",
            payload={
                "artifact_id": str(setup_art_id),
                "framework": setup_info.framework,
                "test_directories": setup_info.test_directories,
                "third_party_deps_needed": setup_info.third_party_deps_needed,
            },
        )
        return {
            "test_setup_artifact_id": str(setup_art_id),
            "current_stage": "detect_test_setup",
        }

    async def prepare_environment_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("prepare_environment", state)
        setup_raw = await _load_testing_artifact(
            ctx.session_factory, str(state["test_setup_artifact_id"])
        )
        setup_info = TestSetupInfo.model_validate(setup_raw)
        if setup_info.third_party_deps_needed and not setup_info.dependency_install_enabled:
            await ctx.audit.record_event(
                ctx.run_id,
                agent="testing",
                event_type="dependencies_not_installed",
                payload={
                    "manifest_files": setup_info.manifest_files,
                    "dependency_install_enabled": False,
                },
            )
        return {"current_stage": "prepare_environment"}

    async def select_tests_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("select_tests", state)
        plan, changed_files, _, _ = await _load_plan_and_inventory(state)
        selected = select_tests(
            plan,
            changed_files,
            repo_path=state.get("repo_path"),
            broad_max_tests=ctx.settings.TEST_BROAD_MAX_TESTS,
            tool_cache=tool_cache,
        )
        selected_art_id = await _save_testing_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="selected_tests",
            name="selected_tests",
            metadata=selected.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="testing",
            event_type="tests_selected",
            payload={
                "artifact_id": str(selected_art_id),
                "relevant_targets": selected.relevant_targets,
                "broad_max_tests": selected.broad_max_tests,
            },
        )
        return {
            "selected_tests_artifact_id": str(selected_art_id),
            "current_stage": "select_tests",
        }

    def _scope_for_selected(selected: SelectedTestsInfo) -> list[str] | Literal["all"]:
        return selected.relevant_targets if selected.relevant_targets else "all"

    async def _persist_test_run(
        result: TestRunResult,
        *,
        existing_ids: list[str] | None = None,
    ) -> tuple[str, list[str]]:
        art_id = await _save_testing_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="test_run",
            name=f"test_run_{result.phase}",
            metadata=result.model_dump(mode="json"),
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="testing",
            event_type="test_run_completed",
            payload={
                "artifact_id": str(art_id),
                "phase": result.phase,
                "exit_code": result.exit_code,
                "classification": result.classification,
                "environment_failure_kind": result.environment_failure_kind,
                "counts": result.counts.model_dump(mode="json"),
                "flaky": result.flaky,
            },
        )
        updated_ids = [*(existing_ids or []), str(art_id)]
        return str(art_id), updated_ids

    async def baseline_relevant_tests_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("baseline_relevant_tests", state)
        sandbox = _require_sandbox(ctx)
        plan, _, file_inventory, base_sha = await _load_plan_and_inventory(state)
        selected = SelectedTestsInfo.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["selected_tests_artifact_id"])
            )
        )
        scope = _scope_for_selected(selected)
        cache_key = compute_test_set_cache_key(base_sha=base_sha, scope=scope, mode="relevant")
        cached = await load_cached_baseline(ctx, cache_key=cache_key)
        await ctx.audit.record_tool_execution(
            ctx.run_id,
            tool_name="baseline_cache_lookup",
            input_summary={"cache_key": cache_key, "cache_hit": cached is not None},
            status="succeeded",
            duration_ms=0,
        )
        if cached is not None:
            art_id, all_ids = await _persist_test_run(
                cached, existing_ids=list(state.get("test_run_artifact_ids") or [])
            )
            return {
                "baseline_test_artifact_id": art_id,
                "test_run_artifact_ids": all_ids,
                "current_stage": "baseline_relevant_tests",
            }

        sandbox_run_id = str(state["sandbox_run_id"])
        allowed_paths = approved_scope_paths(plan)
        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=allowed_paths,
            )
            raw = await sandbox.run_tests(
                sandbox_run_id, scope=scope, mode="relevant", baseline=True
            )
        except SandboxClientError as exc:
            raise _map_testing_sandbox_error(exc, stage="baseline_relevant_tests") from exc

        result = classify_test_run(
            raw,
            phase="baseline",
            repo_top_level_packages=_extract_repo_top_level_packages(file_inventory),
            changed_files=(),
            dependency_install_enabled=ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
        )
        await save_cached_baseline(ctx, cache_key=cache_key, base_sha=base_sha, result=result)
        art_id, all_ids = await _persist_test_run(
            result, existing_ids=list(state.get("test_run_artifact_ids") or [])
        )
        return {
            "baseline_test_artifact_id": art_id,
            "test_run_artifact_ids": all_ids,
            "current_stage": "baseline_relevant_tests",
        }

    async def run_relevant_tests_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("run_relevant_tests", state)
        sandbox = _require_sandbox(ctx)
        plan, changed_files, file_inventory, base_sha = await _load_plan_and_inventory(state)
        selected = SelectedTestsInfo.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["selected_tests_artifact_id"])
            )
        )
        scope = _scope_for_selected(selected)
        sandbox_run_id = str(state["sandbox_run_id"])
        allowed_paths = approved_scope_paths(plan)
        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=allowed_paths,
            )
            raw = await sandbox.run_tests(sandbox_run_id, scope=scope, mode="relevant")
        except SandboxClientError as exc:
            raise _map_testing_sandbox_error(exc, stage="run_relevant_tests") from exc

        result = classify_test_run(
            raw,
            phase="relevant",
            repo_top_level_packages=_extract_repo_top_level_packages(file_inventory),
            changed_files=changed_files,
            dependency_install_enabled=ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
        )
        art_id, all_ids = await _persist_test_run(
            result, existing_ids=list(state.get("test_run_artifact_ids") or [])
        )
        return {
            "relevant_test_artifact_id": art_id,
            "rerun_test_artifact_id": None,
            "broad_test_artifact_id": None,
            "test_run_artifact_ids": all_ids,
            "test_outcome": result.classification,
            "current_stage": "run_relevant_tests",
        }

    async def rerun_failed_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("rerun_failed", state)
        sandbox = _require_sandbox(ctx)
        plan, changed_files, file_inventory, base_sha = await _load_plan_and_inventory(state)
        relevant = TestRunResult.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["relevant_test_artifact_id"])
            )
        )
        failed_ids = [f.test_id for f in relevant.failures if f.test_id]
        if not failed_ids:
            return {
                "rerun_test_artifact_id": None,
                "test_outcome": relevant.classification,
                "current_stage": "rerun_failed",
            }
        selected = SelectedTestsInfo.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["selected_tests_artifact_id"])
            )
        )
        scope = _scope_for_selected(selected)
        sandbox_run_id = str(state["sandbox_run_id"])
        allowed_paths = approved_scope_paths(plan)
        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=allowed_paths,
            )
            raw = await sandbox.run_tests(
                sandbox_run_id,
                scope=scope,
                mode="rerun_failed",
                test_ids=failed_ids,
            )
        except SandboxClientError as exc:
            raise _map_testing_sandbox_error(exc, stage="rerun_failed") from exc

        rerun_res = classify_test_run(
            raw,
            phase="rerun",
            repo_top_level_packages=_extract_repo_top_level_packages(file_inventory),
            changed_files=changed_files,
            dependency_install_enabled=ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
        )
        art_id, all_ids = await _persist_test_run(
            rerun_res, existing_ids=list(state.get("test_run_artifact_ids") or [])
        )
        merged = apply_flaky_rerun(relevant, rerun_res)
        return {
            "rerun_test_artifact_id": art_id,
            "test_run_artifact_ids": all_ids,
            "test_outcome": merged.classification,
            "current_stage": "rerun_failed",
        }

    async def run_broad_tests_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("run_broad_tests", state)
        sandbox = _require_sandbox(ctx)
        plan, changed_files, file_inventory, base_sha = await _load_plan_and_inventory(state)
        relevant = TestRunResult.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["relevant_test_artifact_id"])
            )
        )
        if state.get("rerun_test_artifact_id"):
            rerun_res = TestRunResult.model_validate(
                await _load_testing_artifact(
                    ctx.session_factory, str(state["rerun_test_artifact_id"])
                )
            )
            relevant = apply_flaky_rerun(relevant, rerun_res)

        total_collected = (
            relevant.counts.passed
            + relevant.counts.failed
            + relevant.counts.errors
            + relevant.counts.skipped
        )
        eligible, skip_reason = should_run_broad_suite(
            relevant.classification,
            total_collected,
            broad_max_tests=ctx.settings.TEST_BROAD_MAX_TESTS,
        )
        if not eligible:
            await ctx.audit.record_event(
                ctx.run_id,
                agent="testing",
                event_type="broad_tests_skipped",
                payload={"reason": skip_reason},
            )
            return {"broad_test_artifact_id": None, "current_stage": "run_broad_tests"}

        sandbox_run_id = str(state["sandbox_run_id"])
        allowed_paths = approved_scope_paths(plan)
        try:
            await ensure_sandbox(
                ctx,
                sandbox_run_id=sandbox_run_id,
                base_sha=base_sha,
                allowed_paths=allowed_paths,
            )
            raw = await sandbox.run_tests(sandbox_run_id, scope="all", mode="broad")
        except SandboxClientError as exc:
            raise _map_testing_sandbox_error(exc, stage="run_broad_tests") from exc

        broad_res = classify_test_run(
            raw,
            phase="broad",
            repo_top_level_packages=_extract_repo_top_level_packages(file_inventory),
            changed_files=changed_files,
            dependency_install_enabled=ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED,
        )
        art_id, all_ids = await _persist_test_run(
            broad_res, existing_ids=list(state.get("test_run_artifact_ids") or [])
        )
        return {
            "broad_test_artifact_id": art_id,
            "test_run_artifact_ids": all_ids,
            "current_stage": "run_broad_tests",
        }

    async def aggregate_tests_node(state: InvestigationState) -> dict[str, Any]:
        await _enter_testing_node("aggregate_tests", state)
        plan, _, _, _ = await _load_plan_and_inventory(state)
        created_test_files = [t.path for t in plan.tests if t.action == "add"]

        baseline: TestRunResult | None = None
        if state.get("baseline_test_artifact_id"):
            baseline = TestRunResult.model_validate(
                await _load_testing_artifact(
                    ctx.session_factory, str(state["baseline_test_artifact_id"])
                )
            )

        relevant = TestRunResult.model_validate(
            await _load_testing_artifact(
                ctx.session_factory, str(state["relevant_test_artifact_id"])
            )
        )
        if state.get("rerun_test_artifact_id"):
            rerun_res = TestRunResult.model_validate(
                await _load_testing_artifact(
                    ctx.session_factory, str(state["rerun_test_artifact_id"])
                )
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
                await _load_testing_artifact(
                    ctx.session_factory, str(state["broad_test_artifact_id"])
                )
            )
            broad = compare_with_baseline(
                broad,
                baseline,
                created_test_files=created_test_files,
            )

        def _failure_labels(res: TestRunResult) -> list[dict[str, Any]]:
            labels: list[dict[str, Any]] = []
            for f in res.failures:
                if res.classification == "environment_failure":
                    label = "environment"
                elif f.flaky:
                    label = "flaky"
                else:
                    label = f.origin or "regression"
                labels.append({"test_id": f.test_id, "label": label})
            return labels

        agg_payload: dict[str, Any] = {
            "relevant": relevant.model_dump(mode="json"),
            "broad": broad.model_dump(mode="json") if broad is not None else None,
            "baseline_artifact_id": state.get("baseline_test_artifact_id"),
            "failure_labels": _failure_labels(relevant)
            + (_failure_labels(broad) if broad is not None else []),
        }
        agg_art_id = await _save_testing_artifact(
            ctx.session_factory,
            run_id=ctx.run_id,
            artifact_type="test_run",
            name="test_aggregate",
            metadata=agg_payload,
        )
        await ctx.audit.record_event(
            ctx.run_id,
            agent="testing",
            event_type="tests_aggregated",
            payload={
                "artifact_id": str(agg_art_id),
                "relevant_classification": relevant.classification,
                "broad_classification": broad.classification if broad is not None else None,
                "failure_labels": agg_payload["failure_labels"],
            },
        )

        is_env_failure = relevant.classification == "environment_failure" or (
            broad is not None and broad.classification == "environment_failure"
        )
        if not include_repair_and_review and is_env_failure:
            # Stage A terminal transition: environment failures go straight to human review.
            async with ctx.session_factory() as session:
                task = (
                    await session.execute(select(Task).where(Task.id == ctx.task_id))
                ).scalar_one_or_none()
                run = (
                    await session.execute(select(TaskRun).where(TaskRun.id == ctx.run_id))
                ).scalar_one_or_none()
                if task is not None:
                    task.status = TaskStatus.AWAITING_HUMAN_REVIEW
                    task.current_stage = "needs_human_review"
                if run is not None:
                    run.status = TaskStatus.AWAITING_HUMAN_REVIEW
                await session.commit()
            return {
                "test_outcome": "environment_failure",
                "verification_outcome": "needs_human_review",
                "verification_reasons": [
                    str(relevant.environment_failure_kind or "environment_failure")
                ],
                "current_stage": "needs_human_review",
            }

        return {
            "test_outcome": relevant.classification,
            "current_stage": "aggregate_tests",
        }

    return cast(
        dict[str, Callable[[InvestigationState], Awaitable[dict[str, Any]]]],
        {
            "detect_test_setup": detect_test_setup_node,
            "prepare_environment": prepare_environment_node,
            "select_tests": select_tests_node,
            "baseline_relevant_tests": baseline_relevant_tests_node,
            "run_relevant_tests": run_relevant_tests_node,
            "rerun_failed": rerun_failed_node,
            "run_broad_tests": run_broad_tests_node,
            "aggregate_tests": aggregate_tests_node,
        },
    )
