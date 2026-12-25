"""Verification stage test runner with baseline caching, flaky rerun, and sandbox cleanup."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Literal

from app.models import Artifact
from shared_schemas import compute_canonical_hash
from shared_schemas.testing import TestRunResult
from sqlalchemy import select

from policies.test_classifier import (
    apply_flaky_rerun,
    classify_test_run,
    compare_with_baseline,
)
from tools.sandbox_recovery import ensure_sandbox

if TYPE_CHECKING:
    from worker.runner import WorkerExecutionContext


def compute_test_set_cache_key(
    *,
    base_sha: str,
    scope: list[str] | Literal["all"],
    mode: Literal["relevant", "broad", "rerun_failed"],
    test_ids: list[str] | None = None,
) -> str:
    """Compute a deterministic cache key for baseline test runs per (base_sha, test set)."""
    return compute_canonical_hash(
        {
            "base_sha": base_sha,
            "scope": sorted(scope) if isinstance(scope, list) else "all",
            "mode": mode,
            "test_ids": sorted(test_ids) if test_ids else [],
        }
    )


async def load_cached_baseline(
    ctx: WorkerExecutionContext,
    *,
    cache_key: str,
) -> TestRunResult | None:
    """Look up a cached baseline TestRunResult Artifact for this run."""
    async with ctx.session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(Artifact)
                    .where(
                        Artifact.run_id == ctx.run_id,
                        Artifact.artifact_type == "test_baseline",
                    )
                    .order_by(Artifact.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
    for row in rows:
        meta = dict(row.artifact_metadata)
        if meta.get("cache_key") == cache_key and isinstance(meta.get("result"), dict):
            parsed = TestRunResult.model_validate(meta["result"])
            return parsed.model_copy(update={"baseline_cached": True})
    return None


async def save_cached_baseline(
    ctx: WorkerExecutionContext,
    *,
    cache_key: str,
    base_sha: str,
    result: TestRunResult,
) -> None:
    """Persist a baseline TestRunResult Artifact keyed by (base_sha, test set)."""
    import uuid

    artifact_id = uuid.uuid4()
    async with ctx.session_factory() as session:
        session.add(
            Artifact(
                id=artifact_id,
                run_id=ctx.run_id,
                artifact_type="test_baseline",
                storage_key=f"db://task-runs/{ctx.run_id}/test_baseline_{artifact_id}.json",
                artifact_metadata={
                    "cache_key": cache_key,
                    "base_sha": base_sha,
                    "result": result.model_dump(mode="json"),
                },
            )
        )
        await session.commit()


def should_escalate_to_human_review(result: TestRunResult) -> bool:
    """Return True when test verification must pause for AWAITING_HUMAN_REVIEW.

    When SANDBOX_DEPENDENCY_INSTALL_ENABLED=false and third-party dependencies are missing,
    tests end as environment_failure(dependencies_not_installed) and escalate to human review.
    """
    return (
        result.classification == "environment_failure"
        and result.environment_failure_kind == "dependencies_not_installed"
    )


async def run_verification_tests(
    ctx: WorkerExecutionContext,
    *,
    sandbox_run_id: str,
    base_sha: str,
    allowed_paths: list[str],
    scope: list[str] | Literal["all"],
    mode: Literal["relevant", "broad"] = "relevant",
    repo_top_level_packages: Iterable[str] = (),
    changed_files: Iterable[str] = (),
    created_test_files: Iterable[str] = (),
    dependency_install_enabled: bool | None = None,
    destroy_on_finish: bool = True,
) -> tuple[TestRunResult, TestRunResult | None]:
    """Run modified tests, rerun failed tests once, compare with cached baseline, and cleanup.

    When `destroy_on_finish=True` (default at the end of verification), destroys the
    sandbox in a `finally` block so it is never leaked.
    """
    assert ctx.sandbox_client is not None
    sandbox = ctx.sandbox_client
    dep_enabled = (
        ctx.settings.SANDBOX_DEPENDENCY_INSTALL_ENABLED
        if dependency_install_enabled is None
        else dependency_install_enabled
    )

    try:
        await ensure_sandbox(
            ctx,
            sandbox_run_id=sandbox_run_id,
            base_sha=base_sha,
            allowed_paths=allowed_paths,
        )

        raw_result = await sandbox.run_tests(sandbox_run_id, scope=scope, mode=mode)
        classified = classify_test_run(
            raw_result,
            phase=mode,
            repo_top_level_packages=repo_top_level_packages,
            changed_files=changed_files,
            dependency_install_enabled=dep_enabled,
        )

        if classified.classification == "code_failure" and classified.failures:
            failed_ids = [f.test_id for f in classified.failures]
            raw_rerun = await sandbox.run_tests(
                sandbox_run_id,
                scope=scope,
                mode="rerun_failed",
                test_ids=failed_ids,
            )
            classified_rerun = classify_test_run(
                raw_rerun,
                phase="rerun",
                repo_top_level_packages=repo_top_level_packages,
                changed_files=changed_files,
                dependency_install_enabled=dep_enabled,
            )
            classified = apply_flaky_rerun(classified, classified_rerun)

        baseline_result: TestRunResult | None = None
        if classified.failures:
            cache_key = compute_test_set_cache_key(
                base_sha=base_sha,
                scope=scope,
                mode=mode,
            )
            baseline_result = await load_cached_baseline(ctx, cache_key=cache_key)
            if baseline_result is None:
                await ensure_sandbox(
                    ctx,
                    sandbox_run_id=sandbox_run_id,
                    base_sha=base_sha,
                    allowed_paths=allowed_paths,
                )
                raw_baseline = await sandbox.run_tests(
                    sandbox_run_id,
                    scope=scope,
                    mode=mode,
                    baseline=True,
                )
                baseline_result = classify_test_run(
                    raw_baseline,
                    phase="baseline",
                    repo_top_level_packages=repo_top_level_packages,
                    changed_files=(),
                    dependency_install_enabled=dep_enabled,
                )
                await save_cached_baseline(
                    ctx,
                    cache_key=cache_key,
                    base_sha=base_sha,
                    result=baseline_result,
                )

            classified = compare_with_baseline(
                classified,
                baseline_result,
                created_test_files=created_test_files,
            )

        return classified, baseline_result
    finally:
        if destroy_on_finish:
            try:
                destroyed = await sandbox.destroy_sandbox(sandbox_run_id)
            except Exception:
                destroyed = False
            ctx.active_sandbox_run_id = None
            await ctx.audit.record_event(
                ctx.run_id,
                agent="verification",
                event_type="sandbox_destroyed",
                payload={
                    "sandbox_run_id": sandbox_run_id,
                    "destroyed": destroyed,
                    "cleanup": "verification_finally",
                },
            )
