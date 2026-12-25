"""Deterministic pytest output classifier, flaky rerun merger, and baseline comparator.

Zero LLM calls: all classification is performed from exit codes, OOM/timeout flags,
JUnit XML / text failures, and repository package ownership.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from shared_schemas.testing import (
    EnvironmentFailureKind,
    FailureOrigin,
    TestClassification,
    TestFailure,
    TestPhase,
    TestRunResult,
)

from tools.sandbox_client import RunTestsClientResult

_MODULE_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s+No module named ['\"]([^'\"]+)['\"]")
_IMPORT_ERROR_FROM_RE = re.compile(
    r"ImportError:\s+cannot import name ['\"][^'\"]+['\"] from ['\"]([^'\"]+)['\"]"
)
_IMPORT_ERROR_GENERIC_RE = re.compile(
    r"ImportError:\s+No module named ['\"]?([A-Za-z0-9_.-]+)['\"]?"
)
_CONFTEST_RE = re.compile(r"conftest\.py", re.IGNORECASE)
_COLLECTION_ERROR_RE = re.compile(
    r"(?:ERROR collecting|collection error|Interrupted:\s+\d+\s+errors? during collection)",
    re.IGNORECASE,
)


def extract_missing_module(text: str) -> str | None:
    """Extract the missing module name from ModuleNotFoundError or ImportError text."""
    for pattern in (_MODULE_NOT_FOUND_RE, _IMPORT_ERROR_FROM_RE, _IMPORT_ERROR_GENERIC_RE):
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return None


def _is_repo_owned_module(
    module_name: str,
    *,
    repo_top_level_packages: set[str],
    changed_files: set[str],
) -> bool:
    top_pkg = module_name.split(".", 1)[0]
    if top_pkg in repo_top_level_packages:
        return True

    module_rel_py = module_name.replace(".", "/") + ".py"
    module_rel_init = module_name.replace(".", "/") + "/__init__.py"
    candidates = {
        module_rel_py,
        module_rel_init,
        f"src/{module_rel_py}",
        f"src/{module_rel_init}",
    }
    return any(path.lstrip("./") in candidates for path in changed_files)


def _extract_collection_reason(text: str, failures: list[TestFailure]) -> str:
    if _CONFTEST_RE.search(text):
        return "conftest.py error during test collection"
    for f in failures:
        if f.message:
            return f"Collection error: {f.message}"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("E   ", "ERROR ")):
            return stripped[:300]
    return "Pytest interrupted or failed during test collection"


def classify_test_run(
    raw: RunTestsClientResult,
    *,
    phase: TestPhase,
    repo_top_level_packages: Iterable[str] = (),
    changed_files: Iterable[str] = (),
    dependency_install_enabled: bool = False,
) -> TestRunResult:
    """Deterministically classify a raw sandbox test response into TestRunResult."""
    combined_text = "\n".join(
        part
        for part in (
            raw.stdout,
            raw.stderr,
            *(f.message for f in raw.failures),
            *(f.excerpt for f in raw.failures),
        )
        if part
    )
    repo_pkgs = {pkg.strip() for pkg in repo_top_level_packages if pkg.strip()}
    changed = {p.strip().lstrip("./") for p in changed_files if p.strip()}

    classification: TestClassification
    env_kind: EnvironmentFailureKind | None = None
    reason: str | None = None

    if raw.oom_killed:
        classification = "oom"
        env_kind = "sandbox_oom"
        reason = "Sandbox process killed by cgroup OOM killer"
    elif raw.timed_out:
        classification = "timeout"
        env_kind = "sandbox_timeout"
        reason = f"Test execution timed out after {raw.duration_s:.1f}s"
    elif raw.exit_code == 0:
        classification = "passed"
    elif raw.exit_code == 5:
        classification = "no_tests"
        reason = "No tests collected by pytest"
    elif raw.exit_code == 3:
        classification = "internal_error"
        reason = "Pytest internal error (exit code 3)"
    elif raw.exit_code == 4:
        classification = "usage_error"
        reason = "Pytest command/usage error (exit code 4)"
    elif raw.exit_code == 2:
        missing_mod = extract_missing_module(combined_text)
        if missing_mod is not None:
            if _is_repo_owned_module(
                missing_mod,
                repo_top_level_packages=repo_pkgs,
                changed_files=changed,
            ):
                classification = "code_failure"
                reason = f"Repository/changed module import error: {missing_mod}"
            else:
                classification = "environment_failure"
                env_kind = (
                    "missing_third_party_dependency"
                    if dependency_install_enabled
                    else "dependencies_not_installed"
                )
                reason = f"Missing third-party dependency during collection: {missing_mod}"
        else:
            classification = "collection_error"
            reason = _extract_collection_reason(combined_text, raw.failures)
    elif raw.exit_code == 1:
        # Check if a test failure itself is actually a missing third-party dependency
        missing_mod = extract_missing_module(combined_text)
        if (
            missing_mod is not None
            and not _is_repo_owned_module(
                missing_mod,
                repo_top_level_packages=repo_pkgs,
                changed_files=changed,
            )
            and _COLLECTION_ERROR_RE.search(combined_text)
        ):
            classification = "environment_failure"
            env_kind = (
                "missing_third_party_dependency"
                if dependency_install_enabled
                else "dependencies_not_installed"
            )
            reason = f"Missing third-party dependency: {missing_mod}"
        else:
            classification = "code_failure"
    else:
        classification = "code_failure"
        reason = f"Pytest exited with unexpected code {raw.exit_code}"

    return TestRunResult(
        phase=phase,
        command=raw.command,
        exit_code=raw.exit_code,
        duration_s=raw.duration_s,
        counts=raw.counts,
        failures=list(raw.failures),
        classification=classification,
        environment_failure_kind=env_kind,
        flaky=False,
        output_truncated=raw.output_truncated,
        truncated_failures_count=raw.truncated_failures_count,
        reason=reason,
    )


def apply_flaky_rerun(
    initial: TestRunResult,
    rerun: TestRunResult,
) -> TestRunResult:
    """Merge a single rerun of failed tests into `initial`, marking passing ones flaky."""
    if not initial.failures:
        return initial

    still_failing_ids = {f.test_id for f in rerun.failures}
    updated_failures: list[TestFailure] = []
    any_flaky = False

    for failure in initial.failures:
        if rerun.exit_code == 0 or failure.test_id not in still_failing_ids:
            any_flaky = True
            updated_failures.append(failure.model_copy(update={"flaky": True}))
        else:
            updated_failures.append(failure)

    all_flaky = bool(updated_failures) and all(f.flaky for f in updated_failures)
    new_classification: TestClassification = (
        "passed" if all_flaky and rerun.exit_code == 0 else initial.classification
    )

    return initial.model_copy(
        update={
            "failures": updated_failures,
            "flaky": any_flaky,
            "classification": new_classification,
        }
    )


def compare_with_baseline(
    result: TestRunResult,
    baseline: TestRunResult | None,
    *,
    created_test_files: Iterable[str] = (),
    known_baseline_test_ids: Iterable[str] | None = None,
) -> TestRunResult:
    """Label each failure in `result` as pre_existing, regression, or new_test_failure."""
    if not result.failures or baseline is None:
        return result

    baseline_failed_ids = {f.test_id for f in baseline.failures}
    created_files = {p.strip().lstrip("./") for p in created_test_files if p.strip()}
    known_ids = set(known_baseline_test_ids) if known_baseline_test_ids is not None else None

    labeled_failures: list[TestFailure] = []
    for failure in result.failures:
        origin: FailureOrigin
        file_part = (failure.file or failure.test_id.split("::", 1)[0]).lstrip("./")
        if failure.test_id in baseline_failed_ids:
            origin = "pre_existing"
        elif file_part in created_files or (
            known_ids is not None and failure.test_id not in known_ids
        ):
            origin = "new_test_failure"
        else:
            origin = "regression"
        labeled_failures.append(failure.model_copy(update={"origin": origin}))

    return result.model_copy(update={"failures": labeled_failures})
