"""Pure, deterministic bounded repair decision policy (Stage B)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from shared_schemas.testing import TestFailure, TestRunResult

RepairAction = Literal["proceed_to_review", "repair", "human_review"]


@dataclass(frozen=True)
class RepairDecision:
    """Deterministic outcome of evaluating test results for bounded repair."""

    action: RepairAction
    reason: str | None = None


def _is_test_path(rel_path: str) -> bool:
    norm = rel_path.strip().lstrip("./")
    p = PurePosixPath(norm)
    name = p.name.lower()
    if p.parts and p.parts[0].lower() in {"tests", "test"}:
        return True
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def _innermost_non_test_frame_path(failure: TestFailure) -> str | None:
    """Return the innermost non-test repo frame path, or fall back to failure.file."""
    for frame in reversed(failure.repo_frames):
        path_part = frame.split(":", 1)[0].strip().lstrip("./")
        if path_part and not _is_test_path(path_part):
            return path_part
    if failure.file:
        return failure.file.strip().lstrip("./")
    if "::" in failure.test_id:
        return failure.test_id.split("::", 1)[0].strip().lstrip("./")
    return None


def compute_failure_signature(failures: list[TestFailure]) -> str:
    """Compute a deterministic hash of failing test IDs and normalized messages."""
    items = sorted((f.test_id, f.message.strip()) for f in failures)
    encoded = json.dumps(items, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def decide_repair_action(
    test_result: TestRunResult,
    *,
    approved_scope: set[str],
    repair_attempts: int,
    max_attempts: int = 2,
    previous_failure_signature: str | None = None,
    previous_failure_count: int | None = None,
    budget_remaining: int | None = None,
    min_repair_budget: int = 500,
    broad_result: TestRunResult | None = None,
) -> RepairDecision:
    """Pure deterministic decision function: proceed_to_review | repair | human_review."""
    if test_result.classification in {"environment_failure", "timeout", "oom"}:
        reason = (
            str(test_result.environment_failure_kind).upper()
            if test_result.environment_failure_kind
            else test_result.classification.upper()
        )
        return RepairDecision(action="human_review", reason=reason)

    if test_result.classification in {"internal_error", "usage_error", "no_tests"}:
        return RepairDecision(action="human_review", reason=test_result.classification.upper())

    if broad_result is not None and broad_result.classification in {
        "environment_failure",
        "timeout",
        "oom",
    }:
        reason = (
            str(broad_result.environment_failure_kind).upper()
            if broad_result.environment_failure_kind
            else broad_result.classification.upper()
        )
        return RepairDecision(action="human_review", reason=reason)

    if test_result.classification == "passed":
        if broad_result is not None and broad_result.failures:
            broad_actionable = [
                f for f in broad_result.failures if not f.flaky and f.origin != "pre_existing"
            ]
            if broad_actionable:
                return _evaluate_actionable_failures(
                    broad_actionable,
                    approved_scope=approved_scope,
                    repair_attempts=repair_attempts,
                    max_attempts=max_attempts,
                    previous_failure_signature=previous_failure_signature,
                    previous_failure_count=previous_failure_count,
                    budget_remaining=budget_remaining,
                    min_repair_budget=min_repair_budget,
                )
        return RepairDecision(
            action="proceed_to_review",
            reason="flaky_only" if test_result.flaky else None,
        )

    # For code_failure or collection_error: check if only pre_existing or flaky failures remain
    if test_result.failures:
        if all(f.flaky for f in test_result.failures):
            return RepairDecision(action="proceed_to_review", reason="flaky_only")
        if all(f.origin == "pre_existing" for f in test_result.failures):
            return RepairDecision(action="proceed_to_review", reason="pre_existing_only")

        actionable = [f for f in test_result.failures if not f.flaky and f.origin != "pre_existing"]
        if not actionable:
            return RepairDecision(action="proceed_to_review", reason="pre_existing_only")
    else:
        # e.g. collection_error with no individual TestFailure parsed
        return RepairDecision(action="human_review", reason=test_result.classification.upper())

    return _evaluate_actionable_failures(
        actionable,
        approved_scope=approved_scope,
        repair_attempts=repair_attempts,
        max_attempts=max_attempts,
        previous_failure_signature=previous_failure_signature,
        previous_failure_count=previous_failure_count,
        budget_remaining=budget_remaining,
        min_repair_budget=min_repair_budget,
    )


def _evaluate_actionable_failures(
    actionable: list[TestFailure],
    *,
    approved_scope: set[str],
    repair_attempts: int,
    max_attempts: int,
    previous_failure_signature: str | None,
    previous_failure_count: int | None,
    budget_remaining: int | None,
    min_repair_budget: int,
) -> RepairDecision:
    # Only repair regression or new_test_failure
    if not all(f.origin in {"regression", "new_test_failure", None} for f in actionable):
        return RepairDecision(action="human_review", reason="NON_REPAIRABLE_FAILURE")

    if budget_remaining is not None and budget_remaining < min_repair_budget:
        return RepairDecision(action="human_review", reason="BUDGET_EXHAUSTED")

    if repair_attempts >= max_attempts:
        return RepairDecision(action="human_review", reason="REPAIR_LIMIT_EXCEEDED")

    current_count = len(actionable)
    current_sig = compute_failure_signature(actionable)
    if previous_failure_count is not None and current_count > previous_failure_count:
        return RepairDecision(action="human_review", reason="REPAIR_REGRESSION_WORSE")
    if previous_failure_signature is not None and current_sig == previous_failure_signature:
        return RepairDecision(action="human_review", reason="REPAIR_NO_PROGRESS")

    for failure in actionable:
        fix_path = _innermost_non_test_frame_path(failure)
        if fix_path is None or fix_path not in approved_scope:
            return RepairDecision(action="human_review", reason="REPAIR_OUT_OF_SCOPE")

    return RepairDecision(action="repair")
