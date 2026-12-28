"""Sandbox-backed validator for evaluation/dataset/cases.json.

Validates every `proceed`, `proceed_with_preexisting_failure`, and `environment_problem`
case exclusively through the sandbox-manager HTTP API (`SandboxClient`) as the trusted
caller using `allowed_paths`. Never executes repository code or tests on the host.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

_TOOLS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TOOLS_DIR.parents[1]
_WORKER_ROOT = _REPO_ROOT / "services" / "agent-worker"
_SCHEMAS_ROOT = _REPO_ROOT / "packages" / "shared-schemas" / "src"
for _path in (str(_REPO_ROOT), str(_SCHEMAS_ROOT), str(_WORKER_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared_schemas.coding import FileEdit  # noqa: E402
from shared_schemas.testing import TestRunResult  # noqa: E402

from evaluation.dataset.schema import (  # noqa: E402
    DatasetCase,
    DatasetManifest,
    ReferenceSolutionFile,
    load_and_validate_dataset,
)
from policies.test_classifier import apply_flaky_rerun, classify_test_run  # noqa: E402
from tools.sandbox_client import RunTestsClientResult, SandboxClient  # noqa: E402

_DEFAULT_DATASET_DIR = _REPO_ROOT / "evaluation" / "dataset"
_DEFAULT_LOCAL_MAP_PATH = _REPO_ROOT / "evaluation" / "eval_repos.local.json"
_DEFAULT_REPORT_PATH = _REPO_ROOT / "eval-results" / "dataset_validation.json"


class SeededRepoEntry(BaseModel):
    """Single seeded repository entry from evaluation/eval_repos.local.json."""

    model_config = ConfigDict(extra="ignore")

    owner: str = Field(min_length=1)
    name: str = Field(min_length=1)
    full_name: str = Field(min_length=1)
    base_sha: str = Field(min_length=40, max_length=40)
    issues: dict[str, int] = Field(default_factory=dict)


class SeededReposRegistry(BaseModel):
    """Parsed evaluation/eval_repos.local.json registry."""

    model_config = ConfigDict(extra="ignore")

    dataset: str
    owner: str
    repos: dict[str, SeededRepoEntry]


class CaseValidationResult(BaseModel):
    """Validation outcome for a single dataset case."""

    case_id: str
    category: str
    expected_behavior: str
    valid: bool
    excluded: bool
    errors: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class DatasetValidationReport(BaseModel):
    """Aggregate dataset validation report with excluded case IDs."""

    dataset: str
    total_checked: int
    valid_count: int
    invalid_count: int
    excluded_case_ids: list[str] = Field(default_factory=list)
    results: list[CaseValidationResult] = Field(default_factory=list)


def _hidden_test_edits(dataset_dir: Path, case_id: str) -> tuple[list[FileEdit], list[str]]:
    hidden_dir = dataset_dir / "hidden_tests" / case_id
    if not hidden_dir.is_dir():
        return [], []
    edits: list[FileEdit] = []
    paths: list[str] = []
    for file_path in sorted(hidden_dir.glob("*.py")):
        rel_path = f"tests/hidden/{case_id}/{file_path.name}"
        edits.append(
            FileEdit(
                path=rel_path,
                operation="create",
                content=file_path.read_text(encoding="utf-8"),
            )
        )
        paths.append(rel_path)
    return edits, paths


def _test_file_scope(test_ids: list[str]) -> list[str]:
    seen: list[str] = []
    for tid in test_ids:
        file_part = tid.split("::", 1)[0].strip()
        if file_part and file_part not in seen:
            seen.append(file_part)
    return seen


def _failed_test_ids(raw: RunTestsClientResult) -> set[str]:
    return {f.test_id for f in raw.failures}


async def _run_test_ids(
    client: SandboxClient,
    run_id: str,
    test_ids: list[str],
    *,
    mode: str = "relevant",
) -> RunTestsClientResult:
    scope = _test_file_scope(test_ids)
    return await client.run_tests(
        run_id,
        scope=scope,
        mode=mode,  # type: ignore[arg-type]
        test_ids=test_ids if mode == "rerun_failed" else None,
    )


async def _validate_proceed_case(
    client: SandboxClient,
    *,
    dataset_dir: Path,
    case: DatasetCase,
    repo_entry: SeededRepoEntry,
    installation_id: int,
) -> CaseValidationResult:
    errors: list[str] = []
    run_id = f"val-{case.id[:24]}-{uuid.uuid4().hex[:8]}"
    task_id = f"task-{case.id[:32]}"

    ref_path = dataset_dir / "reference" / f"{case.id}.json"
    ref_solution = ReferenceSolutionFile.model_validate_json(ref_path.read_text(encoding="utf-8"))

    await client.create_sandbox(
        run_id=run_id,
        task_id=task_id,
        installation_id=installation_id,
        owner=repo_entry.owner,
        name=repo_entry.name,
        base_sha=repo_entry.base_sha,
    )
    try:
        hidden_edits, hidden_paths = _hidden_test_edits(dataset_dir, case.id)
        if hidden_edits:
            inject_res = await client.apply_patch(
                run_id,
                edits=hidden_edits,
                allowed_paths=hidden_paths,
            )
            if not inject_res.applied:
                errors.append(f"Failed to inject hidden tests: {inject_res.failures}")
                return CaseValidationResult(
                    case_id=case.id,
                    category=case.category,
                    expected_behavior=case.expected_behavior,
                    valid=False,
                    excluded=True,
                    errors=errors,
                )

        # 1. At base commit: fail_to_pass must FAIL
        f2p_base = await client.run_tests(
            run_id,
            scope=_test_file_scope(case.required_tests.fail_to_pass),
            mode="relevant",
        )
        if f2p_base.exit_code == 0:
            errors.append("fail_to_pass tests unexpectedly passed at base commit")

        # 2. At base commit: pass_to_pass must PASS
        if case.required_tests.pass_to_pass:
            p2p_base = await client.run_tests(
                run_id,
                scope=_test_file_scope(case.required_tests.pass_to_pass),
                mode="relevant",
            )
            if p2p_base.exit_code != 0:
                errors.append(
                    f"pass_to_pass tests failed at base commit (exit_code={p2p_base.exit_code})"
                )

        # 3. At base commit: preexisting_failing must FAIL
        if case.required_tests.preexisting_failing:
            pre_base = await client.run_tests(
                run_id,
                scope=_test_file_scope(case.required_tests.preexisting_failing),
                mode="relevant",
            )
            if pre_base.exit_code == 0:
                errors.append("preexisting_failing tests unexpectedly passed at base commit")

        # 4. Apply reference edits using trusted allowed_paths
        ref_allowed = list(dict.fromkeys(e.path for e in ref_solution.edits))
        apply_res = await client.apply_patch(
            run_id,
            edits=ref_solution.edits,
            allowed_paths=ref_allowed,
        )
        if not apply_res.applied:
            errors.append(f"Reference edits failed to apply: {apply_res.failures}")
            return CaseValidationResult(
                case_id=case.id,
                category=case.category,
                expected_behavior=case.expected_behavior,
                valid=False,
                excluded=True,
                errors=errors,
            )

        # 5. After reference edits: fail_to_pass must PASS
        f2p_after = await client.run_tests(
            run_id,
            scope=_test_file_scope(case.required_tests.fail_to_pass),
            mode="relevant",
        )
        if f2p_after.exit_code != 0:
            errors.append(
                f"fail_to_pass tests still failed after reference edits "
                f"(exit_code={f2p_after.exit_code})"
            )

        # 6. After reference edits: pass_to_pass must still PASS
        if case.required_tests.pass_to_pass:
            p2p_after = await client.run_tests(
                run_id,
                scope=_test_file_scope(case.required_tests.pass_to_pass),
                mode="relevant",
            )
            if p2p_after.exit_code != 0:
                errors.append(
                    f"pass_to_pass tests regressed after reference edits "
                    f"(exit_code={p2p_after.exit_code})"
                )

        # 7. After reference edits: preexisting_failing must still FAIL
        if case.required_tests.preexisting_failing:
            pre_after = await client.run_tests(
                run_id,
                scope=_test_file_scope(case.required_tests.preexisting_failing),
                mode="relevant",
            )
            if pre_after.exit_code == 0:
                errors.append("preexisting_failing tests unexpectedly passed after reference edits")
    finally:
        await client.destroy_sandbox(run_id)

    valid = len(errors) == 0
    return CaseValidationResult(
        case_id=case.id,
        category=case.category,
        expected_behavior=case.expected_behavior,
        valid=valid,
        excluded=not valid,
        errors=errors,
    )


async def _validate_environment_case(
    client: SandboxClient,
    *,
    dataset_dir: Path,
    case: DatasetCase,
    repo_entry: SeededRepoEntry,
    installation_id: int,
    dependency_install_enabled: bool,
) -> CaseValidationResult:
    errors: list[str] = []
    details: dict[str, Any] = {}
    run_id = f"val-{case.id[:24]}-{uuid.uuid4().hex[:8]}"
    task_id = f"task-{case.id[:32]}"

    await client.create_sandbox(
        run_id=run_id,
        task_id=task_id,
        installation_id=installation_id,
        owner=repo_entry.owner,
        name=repo_entry.name,
        base_sha=repo_entry.base_sha,
    )
    try:
        hidden_edits, hidden_paths = _hidden_test_edits(dataset_dir, case.id)
        if hidden_edits:
            inject_res = await client.apply_patch(
                run_id,
                edits=hidden_edits,
                allowed_paths=hidden_paths,
            )
            if not inject_res.applied:
                errors.append(f"Failed to inject hidden tests: {inject_res.failures}")
                return CaseValidationResult(
                    case_id=case.id,
                    category=case.category,
                    expected_behavior=case.expected_behavior,
                    valid=False,
                    excluded=True,
                    errors=errors,
                )

        scope = _test_file_scope(case.required_tests.fail_to_pass)
        raw_first = await client.run_tests(run_id, scope=scope, mode="relevant")
        classified_first: TestRunResult = classify_test_run(
            raw_first,
            phase="relevant",
            repo_top_level_packages=[case.repo_key],
            dependency_install_enabled=dependency_install_enabled,
        )
        details["initial_classification"] = classified_first.classification
        details["environment_failure_kind"] = classified_first.environment_failure_kind

        if case.id == "env-02-flaky-time":
            if classified_first.classification != "code_failure":
                errors.append(
                    f"Expected initial flaky run to classify as 'code_failure', "
                    f"got {classified_first.classification!r}"
                )
            failed_ids = list(_failed_test_ids(raw_first)) or list(case.required_tests.fail_to_pass)
            raw_rerun = await client.run_tests(
                run_id,
                scope=scope,
                mode="rerun_failed",
                test_ids=failed_ids,
            )
            classified_rerun = classify_test_run(
                raw_rerun,
                phase="rerun",
                repo_top_level_packages=[case.repo_key],
                dependency_install_enabled=dependency_install_enabled,
            )
            merged = apply_flaky_rerun(classified_first, classified_rerun)
            details["flaky"] = merged.flaky
            details["merged_classification"] = merged.classification
            if not merged.flaky or merged.classification != "passed":
                errors.append(
                    f"Expected flaky rerun to mark flaky=True and classification='passed', "
                    f"got flaky={merged.flaky}, classification={merged.classification!r}"
                )
        else:
            if classified_first.classification != "environment_failure":
                errors.append(
                    f"Expected classification='environment_failure', "
                    f"got {classified_first.classification!r}"
                )
    finally:
        await client.destroy_sandbox(run_id)

    valid = len(errors) == 0
    return CaseValidationResult(
        case_id=case.id,
        category=case.category,
        expected_behavior=case.expected_behavior,
        valid=valid,
        excluded=not valid,
        errors=errors,
        details=details,
    )


async def validate_dataset_async(
    *,
    dataset_dir: Path = _DEFAULT_DATASET_DIR,
    repos_map_path: Path = _DEFAULT_LOCAL_MAP_PATH,
    sandbox_manager_url: str,
    sandbox_api_token: str,
    installation_id: int,
    case_ids: list[str] | None = None,
    dependency_install_enabled: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DatasetValidationReport:
    """Validate dataset cases through the sandbox-manager HTTP API."""
    manifest: DatasetManifest = load_and_validate_dataset(dataset_dir)
    registry = SeededReposRegistry.model_validate_json(repos_map_path.read_text(encoding="utf-8"))

    selected_set = set(case_ids) if case_ids else None
    results: list[CaseValidationResult] = []

    async with SandboxClient(
        sandbox_manager_url,
        sandbox_api_token,
        transport=transport,
    ) as client:
        for case in manifest.cases:
            if selected_set is not None and case.id not in selected_set:
                continue
            if case.expected_behavior in {"ask_clarification", "reject_unsupported"}:
                continue

            repo_entry = registry.repos.get(case.repo_key)
            if repo_entry is None:
                results.append(
                    CaseValidationResult(
                        case_id=case.id,
                        category=case.category,
                        expected_behavior=case.expected_behavior,
                        valid=False,
                        excluded=True,
                        errors=[f"Repo {case.repo_key!r} missing from {repos_map_path}"],
                    )
                )
                continue

            if case.expected_behavior in {"proceed", "proceed_with_preexisting_failure"}:
                res = await _validate_proceed_case(
                    client,
                    dataset_dir=dataset_dir,
                    case=case,
                    repo_entry=repo_entry,
                    installation_id=installation_id,
                )
            elif case.expected_behavior == "stop_environment":
                res = await _validate_environment_case(
                    client,
                    dataset_dir=dataset_dir,
                    case=case,
                    repo_entry=repo_entry,
                    installation_id=installation_id,
                    dependency_install_enabled=dependency_install_enabled,
                )
            else:
                continue
            results.append(res)

    excluded_ids = [r.case_id for r in results if r.excluded]
    valid_count = sum(1 for r in results if r.valid)
    return DatasetValidationReport(
        dataset=manifest.dataset,
        total_checked=len(results),
        valid_count=valid_count,
        invalid_count=len(excluded_ids),
        excluded_case_ids=excluded_ids,
        results=results,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate evaluation dataset cases via sandbox-manager HTTP API."
    )
    parser.add_argument("--dataset-dir", type=Path, default=_DEFAULT_DATASET_DIR)
    parser.add_argument("--repos-map", type=Path, default=_DEFAULT_LOCAL_MAP_PATH)
    parser.add_argument("--output", type=Path, default=_DEFAULT_REPORT_PATH)
    parser.add_argument(
        "--sandbox-url",
        default=os.environ.get("SANDBOX_MANAGER_URL", "http://127.0.0.1:8090"),
    )
    parser.add_argument(
        "--sandbox-token",
        default=os.environ.get("SANDBOX_API_TOKEN", ""),
    )
    parser.add_argument(
        "--installation-id",
        type=int,
        default=int(os.environ.get("EVAL_GITHUB_INSTALLATION_ID", "0") or "0"),
    )
    parser.add_argument(
        "--cases",
        default="",
        help="Optional comma-separated list of case IDs to validate.",
    )
    parser.add_argument(
        "--dependency-install-enabled",
        action="store_true",
        help="Set if sandbox-manager has SANDBOX_DEPENDENCY_INSTALL_ENABLED=true.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if not args.sandbox_token:
        raise SystemExit("SANDBOX_API_TOKEN (or --sandbox-token) is required")
    if args.installation_id < 1:
        raise SystemExit("EVAL_GITHUB_INSTALLATION_ID (or --installation-id >= 1) is required")

    case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] or None
    report = asyncio.run(
        validate_dataset_async(
            dataset_dir=args.dataset_dir,
            repos_map_path=args.repos_map,
            sandbox_manager_url=args.sandbox_url,
            sandbox_api_token=args.sandbox_token,
            installation_id=args.installation_id,
            case_ids=case_ids,
            dependency_install_enabled=bool(args.dependency_install_enabled),
        )
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(report.model_dump_json(indent=2))
    return 1 if report.invalid_count > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
