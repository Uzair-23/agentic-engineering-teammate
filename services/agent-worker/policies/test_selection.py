"""Deterministic test setup detection and relevant/broad test selection (Stage A)."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from repo_tools.cache import RepositoryToolCache
from repo_tools.repo import find_tests_for_file
from repo_tools.schemas import FindTestsForFileInput
from shared_schemas import ImplementationPlan
from shared_schemas.command_policy import CommandPolicyError, ensure_allowed_command


class TestSetupInfo(BaseModel):
    """Deterministic test environment and framework detection output."""

    model_config = ConfigDict(extra="forbid")

    framework: str = "pytest"
    test_directories: list[str] = Field(default_factory=list)
    third_party_deps_needed: bool = False
    dependency_install_enabled: bool = False
    manifest_files: list[str] = Field(default_factory=list)


class SelectedTestsInfo(BaseModel):
    """Deterministic test selection output (no raw command strings)."""

    model_config = ConfigDict(extra="forbid")

    relevant_targets: list[str] = Field(default_factory=list)
    broad_max_tests: int = Field(ge=1)
    from_plan_tests: list[str] = Field(default_factory=list)
    from_changed_files: list[str] = Field(default_factory=list)
    from_plan_commands: list[str] = Field(default_factory=list)


def detect_test_setup(
    repo_recon: dict[str, Any],
    file_inventory: list[str],
    *,
    dependency_install_enabled: bool,
) -> TestSetupInfo:
    """Deterministically detect pytest framework, test directories, and dependency manifests."""
    raw_frameworks = repo_recon.get("test_frameworks")
    if isinstance(raw_frameworks, list):
        frameworks = [str(f).strip().lower() for f in raw_frameworks if str(f).strip()]
    else:
        single = str(repo_recon.get("test_framework") or "").strip().lower()
        frameworks = [single] if single else []

    if frameworks and "pytest" not in frameworks:
        raise ValueError(f"Unsupported test framework(s): {frameworks}; only pytest is supported")

    test_dirs: list[str] = []
    seen_dirs: set[str] = set()
    manifest_files: list[str] = []
    for raw_path in sorted(file_inventory):
        norm = raw_path.strip().lstrip("./")
        if not norm:
            continue
        p = PurePosixPath(norm)
        name = p.name.lower()
        if norm == "pyproject.toml" or (name.startswith("requirements") and name.endswith(".txt")):
            manifest_files.append(norm)
        if p.parts and p.parts[0].lower() in {"tests", "test"} and p.parts[0] not in seen_dirs:
            seen_dirs.add(p.parts[0])
            test_dirs.append(p.parts[0])
        elif name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
            parent = p.parent.as_posix() if p.parent.as_posix() != "." else "."
            if parent not in seen_dirs:
                seen_dirs.add(parent)
                test_dirs.append(parent)

    third_party_needed = bool(repo_recon.get("third_party_deps_needed")) or bool(manifest_files)
    return TestSetupInfo(
        framework="pytest",
        test_directories=test_dirs,
        third_party_deps_needed=third_party_needed,
        dependency_install_enabled=dependency_install_enabled,
        manifest_files=manifest_files,
    )


def _extract_targets_from_plan_commands(commands: list[str]) -> list[str]:
    targets: list[str] = []
    seen: set[str] = set()
    for cmd in commands:
        try:
            res = ensure_allowed_command(cmd)
        except CommandPolicyError:
            continue
        if res.executable != "pytest":
            continue
        # Extract nodeid / path arguments from validated argv (never run raw cmd)
        for tok in res.argv[1:]:
            if tok.startswith("-"):
                continue
            if ("::" in tok or tok in res.target_paths) and tok not in seen:
                seen.add(tok)
                targets.append(tok)
        for tp in res.target_paths:
            if tp not in seen and not any(t.startswith(f"{tp}::") for t in targets):
                seen.add(tp)
                targets.append(tp)
    return targets


def select_tests(
    plan: ImplementationPlan,
    changed_files: list[str],
    *,
    repo_path: str | None,
    broad_max_tests: int = 500,
    tool_cache: RepositoryToolCache | None = None,
) -> SelectedTestsInfo:
    """Deterministically select test paths/nodeids from plan, changed files, and commands."""
    from_plan_tests = [t.path for t in plan.tests if t.path]

    from_changed_files: list[str] = []
    if repo_path and Path(repo_path).is_dir():
        for cf in changed_files:
            try:
                out = find_tests_for_file(
                    FindTestsForFileInput(repo_path=repo_path, relative_path=cf),
                    cache=tool_cache,
                )
                for cand in out.candidates:
                    if cand.path not in from_changed_files:
                        from_changed_files.append(cand.path)
            except Exception:
                continue

    from_plan_commands = _extract_targets_from_plan_commands(plan.test_commands)

    merged: list[str] = []
    seen: set[str] = set()
    for item in (*from_plan_tests, *from_changed_files, *from_plan_commands):
        norm = item.strip()
        if norm and norm not in seen:
            seen.add(norm)
            merged.append(norm)

    return SelectedTestsInfo(
        relevant_targets=merged,
        broad_max_tests=broad_max_tests,
        from_plan_tests=from_plan_tests,
        from_changed_files=from_changed_files,
        from_plan_commands=from_plan_commands,
    )


def should_run_broad_suite(
    relevant_result_classification: str,
    relevant_total_collected: int,
    *,
    broad_max_tests: int,
) -> tuple[bool, str]:
    """Run broad suite ONLY if relevant tests pass AND collected test count < broad_max_tests."""
    if relevant_result_classification != "passed":
        return False, f"relevant_not_passed:{relevant_result_classification}"
    if relevant_total_collected >= broad_max_tests:
        return False, f"collected_count_exceeds_limit:{relevant_total_collected}>={broad_max_tests}"
    return True, "eligible"
