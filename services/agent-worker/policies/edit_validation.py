"""Deterministic pre-sandbox edit validation against approved plan scope, denylists, and caps."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath

from repo_tools.security import _BINARY_EXTENSIONS, is_sensitive_path
from shared_schemas import FileEdit, ImplementationPlan


@dataclass(frozen=True)
class EditValidationResult:
    """Result of validating a batch of FileEdits before sending to sandbox-manager."""

    valid: bool
    failure_reason: str | None = None
    blocking_errors: list[str] = field(default_factory=list)
    allowed_paths: tuple[str, ...] = ()
    normalized_edits: tuple[FileEdit, ...] = ()


def _normalize_rel_path(raw_path: str) -> tuple[str | None, str | None]:
    if not raw_path or "\x00" in raw_path:
        return None, "Path must be non-empty and free of null bytes"
    stripped = raw_path.strip()
    if not stripped or stripped != raw_path:
        return None, f"Path has surrounding whitespace or is empty: {raw_path!r}"
    if stripped.startswith(("/", "\\")) or (len(stripped) >= 2 and stripped[1] == ":"):
        return None, f"Absolute paths are forbidden: {raw_path!r}"
    if "\\" in stripped:
        return None, f"Backslashes are forbidden in path: {raw_path!r}"
    parts = [p for p in stripped.split("/") if p not in {"", "."}]
    if not parts:
        return None, f"Invalid empty path: {raw_path!r}"
    if any(part == ".." for part in parts):
        return None, f"Path traversal ('..') is forbidden: {raw_path!r}"
    if any(part.lower() == ".git" for part in parts):
        return None, f".git paths are forbidden: {raw_path!r}"
    normalized = PurePosixPath(*parts).as_posix()
    if is_sensitive_path(normalized):
        return None, f"Denylisted sensitive path is forbidden: {normalized!r}"
    return normalized, None


def approved_scope_paths(plan: ImplementationPlan) -> list[str]:
    """Return deduplicated normalized POSIX paths from approved files_to_change and tests."""
    scope: list[str] = []
    seen: set[str] = set()
    for raw in [*(c.path for c in plan.files_to_change), *(t.path for t in plan.tests)]:
        norm, err = _normalize_rel_path(raw)
        if err is None and norm is not None and norm not in seen:
            seen.add(norm)
            scope.append(norm)
    return scope


def validate_edits_before_sandbox(
    edits: list[FileEdit],
    *,
    approved_plan: ImplementationPlan,
    existing_paths: set[str] | None = None,
    max_files: int = 10,
    max_replacements_per_file: int = 10,
    max_edit_chars: int = 24_000,
    min_old_text_chars: int = 10,
) -> EditValidationResult:
    """Validate FileEdit list deterministically before any request is sent to the sandbox."""
    allowed_list = approved_scope_paths(approved_plan)
    allowed_set = set(allowed_list)

    if not edits:
        return EditValidationResult(
            valid=False,
            failure_reason="EDIT_APPLY_FAILED",
            blocking_errors=["Edit batch must contain at least one FileEdit"],
            allowed_paths=tuple(allowed_list),
        )

    scope_errors: list[str] = []
    other_errors: list[str] = []

    if len(edits) > max_files:
        other_errors.append(
            f"Edit batch modifies {len(edits)} files, exceeding CODING_MAX_FILES={max_files}"
        )

    seen_paths: set[str] = set()
    normalized_edits: list[FileEdit] = []
    total_edit_chars = 0

    for idx, edit in enumerate(edits):
        norm_path, path_err = _normalize_rel_path(edit.path)
        if path_err is not None or norm_path is None:
            scope_errors.append(f"edits[{idx}]: {path_err}")
            continue

        if norm_path not in allowed_set:
            scope_errors.append(
                f"edits[{idx}]: path {norm_path!r} is outside approved plan files_to_change/tests"
            )
            continue

        if norm_path in seen_paths:
            other_errors.append(f"edits[{idx}]: duplicate edit for path {norm_path!r}")
            continue
        seen_paths.add(norm_path)

        suffix = PurePosixPath(norm_path).suffix.lower()
        if suffix in _BINARY_EXTENSIONS:
            other_errors.append(f"edits[{idx}]: binary file extension forbidden ({norm_path!r})")
            continue

        if existing_paths is not None:
            if edit.operation == "create" and norm_path in existing_paths:
                other_errors.append(
                    f"edits[{idx}]: create target already exists in workspace: {norm_path!r}"
                )
                continue
            if edit.operation == "modify" and norm_path not in existing_paths:
                other_errors.append(
                    f"edits[{idx}]: modify target does not exist in workspace: {norm_path!r}"
                )
                continue

        if edit.operation == "create":
            assert edit.content is not None
            if "\x00" in edit.content:
                other_errors.append(f"edits[{idx}]: null bytes are forbidden in {norm_path!r}")
                continue
            total_edit_chars += len(edit.content)
            normalized_edits.append(edit.model_copy(update={"path": norm_path}))
            continue

        assert edit.replacements is not None
        if len(edit.replacements) > max_replacements_per_file:
            other_errors.append(
                f"edits[{idx}]: {len(edit.replacements)} replacements exceeds "
                f"CODING_MAX_REPLACEMENTS_PER_FILE={max_replacements_per_file}"
            )
            continue

        rep_failed = False
        for r_idx, rep in enumerate(edit.replacements):
            if "\x00" in rep.old_text or "\x00" in rep.new_text:
                other_errors.append(f"edits[{idx}].replacements[{r_idx}]: null bytes are forbidden")
                rep_failed = True
                continue
            if not rep.old_text.strip():
                other_errors.append(
                    f"edits[{idx}].replacements[{r_idx}]: old_text must not be whitespace-only"
                )
                rep_failed = True
                continue
            if len(rep.old_text) < min_old_text_chars:
                other_errors.append(
                    f"edits[{idx}].replacements[{r_idx}]: old_text length ({len(rep.old_text)}) "
                    f"is below CODING_MIN_OLD_TEXT_CHARS={min_old_text_chars}"
                )
                rep_failed = True
                continue
            total_edit_chars += len(rep.new_text)

        if not rep_failed:
            normalized_edits.append(edit.model_copy(update={"path": norm_path}))

    if total_edit_chars > max_edit_chars:
        other_errors.append(
            f"Total edit size ({total_edit_chars} chars) exceeds "
            f"CODING_MAX_EDIT_CHARS={max_edit_chars}"
        )

    all_errors = [*scope_errors, *other_errors]
    if all_errors:
        failure_reason = "SCOPE_VIOLATION" if scope_errors else "EDIT_APPLY_FAILED"
        return EditValidationResult(
            valid=False,
            failure_reason=failure_reason,
            blocking_errors=all_errors,
            allowed_paths=tuple(allowed_list),
        )

    return EditValidationResult(
        valid=True,
        failure_reason=None,
        blocking_errors=[],
        allowed_paths=tuple(allowed_list),
        normalized_edits=tuple(normalized_edits),
    )
