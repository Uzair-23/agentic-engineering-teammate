"""Deterministic plan validation against checkout filesystem, limits, and policies."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from shared_schemas import ImplementationPlan, PlanValidationResult

from policies.command_policy import validate_allowed_command
from tools.security import ToolSecurityError, is_sensitive_path, validate_repo_path

_CI_PATH_PREFIXES = (".github/workflows/", ".circleci/", ".buildkite/")
_CI_EXACT_NAMES = frozenset({".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml", "jenkinsfile"})
_DEPENDENCY_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "pipfile",
        "pipfile.lock",
        "setup.py",
        "setup.cfg",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
    }
)
_AUTH_TOKEN_RE = re.compile(
    r"(?:^|[/_.-])(auth|oauth|jwt|secret|secrets|password|passwords|"
    r"credential|credentials|token|tokens|rbac|permission|permissions|session|acl)(?:[/_.-]|$)",
    re.IGNORECASE,
)


def _normalize_posix(raw_path: str) -> str:
    parts = [p for p in raw_path.strip().replace("\\", "/").split("/") if p not in {"", "."}]
    return PurePosixPath(*parts).as_posix() if parts else raw_path.strip()


def _is_git_path(raw_path: str) -> bool:
    parts = [
        p.lower() for p in raw_path.strip().replace("\\", "/").split("/") if p not in {"", "."}
    ]
    return ".git" in parts


def _validate_plan_path(
    repo_root: Path,
    raw_path: str,
    *,
    field_label: str,
) -> tuple[Path | None, str | None, str | None]:
    """Validate a single plan path; returns `(resolved_target, normalized_rel, error)`."""
    if not raw_path or not raw_path.strip() or "\x00" in raw_path:
        return None, None, f"{field_label}: path must be non-empty"

    stripped = raw_path.strip()
    if "\\" in stripped:
        return None, None, f"{field_label}: backslashes are forbidden in path {raw_path!r}"
    if _is_git_path(stripped):
        return None, None, f"{field_label}: .git paths are forbidden ({raw_path!r})"

    try:
        target, safe_rel = validate_repo_path(repo_root, stripped)
    except ToolSecurityError as exc:
        return None, None, f"{field_label}: {exc}"

    if is_sensitive_path(safe_rel):
        return None, None, f"{field_label}: sensitive path blocked ({safe_rel!r})"

    return target, safe_rel, None


def _collect_path_warnings(rel_path: str) -> list[str]:
    warnings: list[str] = []
    lowered = rel_path.lower()
    name = PurePosixPath(lowered).name

    if lowered.startswith(_CI_PATH_PREFIXES) or name in _CI_EXACT_NAMES:
        warnings.append(f"Plan touches CI workflow configuration: {rel_path}")

    if (
        name == "dockerfile"
        or name.startswith("dockerfile.")
        or name.endswith(".dockerfile")
        or name == ".dockerignore"
        or (name.startswith("docker-compose") and name.endswith((".yml", ".yaml")))
    ):
        warnings.append(f"Plan touches Docker/container configuration: {rel_path}")

    if (
        name in _DEPENDENCY_MANIFEST_NAMES
        or (name.startswith("requirements") and name.endswith(".txt"))
        or ("/requirements/" in f"/{lowered}" and name.endswith(".txt"))
    ):
        warnings.append(f"Plan touches dependency manifest: {rel_path}")

    if _AUTH_TOKEN_RE.search(lowered):
        warnings.append(f"Plan touches auth/secret-related file: {rel_path}")

    return warnings


def validate_plan_against_repo(
    plan: ImplementationPlan,
    *,
    repo_root: Path,
    relevant_files: list[str],
    max_steps: int,
    max_files: int,
    repair_attempts: int = 0,
) -> PlanValidationResult:
    """Deterministically validate an ImplementationPlan with zero LLM calls."""
    blocking_errors: list[str] = []
    warnings: list[str] = []

    if len(plan.steps) > max_steps:
        blocking_errors.append(
            f"Plan has {len(plan.steps)} steps, exceeding PLAN_MAX_STEPS={max_steps}"
        )

    if len(plan.files_to_change) > max_files:
        blocking_errors.append(
            f"Plan has {len(plan.files_to_change)} files_to_change, "
            f"exceeding PLAN_MAX_FILES={max_files}"
        )

    # Validate all paths across steps, files_to_change, and tests.
    mutated_paths: list[str] = []
    seen_mutated: set[str] = set()

    def _record_mutated(path: str) -> None:
        if path not in seen_mutated:
            seen_mutated.add(path)
            mutated_paths.append(path)

    for step in plan.steps:
        for file_path in step.files:
            _, safe_rel, err = _validate_plan_path(
                repo_root,
                file_path,
                field_label=f"steps[{step.id}].files",
            )
            if err is not None:
                blocking_errors.append(err)
            elif safe_rel is not None and step.type in {"modify", "create"}:
                _record_mutated(safe_rel)

    normalized_relevant = {_normalize_posix(p) for p in relevant_files if p.strip()}
    seen_change_targets: set[str] = set()

    for idx, change in enumerate(plan.files_to_change):
        target, safe_rel, err = _validate_plan_path(
            repo_root,
            change.path,
            field_label=f"files_to_change[{idx}].path",
        )
        if err is not None or target is None or safe_rel is None:
            if err is not None:
                blocking_errors.append(err)
            continue

        if safe_rel in seen_change_targets:
            blocking_errors.append(f"Duplicate files_to_change entry for {safe_rel!r}")
        seen_change_targets.add(safe_rel)
        _record_mutated(safe_rel)

        if change.change == "modify" and not target.is_file():
            blocking_errors.append(
                f"files_to_change[{idx}]: 'modify' target does not exist in checkout: {safe_rel!r}"
            )
        elif change.change == "create" and target.exists():
            blocking_errors.append(
                f"files_to_change[{idx}]: 'create' target already exists in checkout: {safe_rel!r}"
            )

        if safe_rel not in normalized_relevant:
            warnings.append(
                f"File in files_to_change was not in investigation relevant_files: {safe_rel}"
            )

    for idx, test_item in enumerate(plan.tests):
        target, safe_rel, err = _validate_plan_path(
            repo_root,
            test_item.path,
            field_label=f"tests[{idx}].path",
        )
        if err is not None or target is None or safe_rel is None:
            if err is not None:
                blocking_errors.append(err)
            continue
        _record_mutated(safe_rel)

    for idx, cmd in enumerate(plan.test_commands):
        cmd_res = validate_allowed_command(cmd)
        if not cmd_res.allowed:
            blocking_errors.append(
                f"test_commands[{idx}] rejected by command allowlist: {cmd_res.reason}"
            )
            continue
        for target_path in cmd_res.target_paths:
            _, _, err = _validate_plan_path(
                repo_root,
                target_path,
                field_label=f"test_commands[{idx}] target",
            )
            if err is not None:
                blocking_errors.append(err)

    for path in mutated_paths:
        warnings.extend(_collect_path_warnings(path))

    if not plan.tests:
        warnings.append("Plan does not include any tests")

    deduped_warnings = list(dict.fromkeys(warnings))
    return PlanValidationResult(
        valid=len(blocking_errors) == 0,
        blocking_errors=blocking_errors,
        warnings=deduped_warnings,
        repair_attempts=repair_attempts,
    )
