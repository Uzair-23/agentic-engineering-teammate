from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from repo_tools.security import (
    _BINARY_EXTENSIONS,
    PathTraversalError,
    SensitiveFileAccessError,
    ToolSecurityError,
    is_binary_file,
    is_sensitive_path,
)


class TextReplacement(BaseModel):
    """Exact single-occurrence substring replacement."""

    model_config = ConfigDict(extra="forbid")

    old_text: str = Field(min_length=1)
    new_text: str


class FileEdit(BaseModel):
    """Structured per-file edit operation (modify or create)."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    operation: Literal["modify", "create"]
    replacements: list[TextReplacement] | None = None
    content: str | None = None

    @model_validator(mode="after")
    def _validate_shape(self) -> FileEdit:
        if self.operation == "modify":
            if not self.replacements:
                raise ValueError("modify operation requires non-empty replacements")
            if self.content is not None:
                raise ValueError("modify operation must not specify content")
        else:
            if self.content is None:
                raise ValueError("create operation requires content")
            if self.replacements is not None:
                raise ValueError("create operation must not specify replacements")
        return self


class ApplyEditsInput(BaseModel):
    """Input for atomic all-or-nothing batch file edits inside a workspace."""

    model_config = ConfigDict(extra="forbid")

    repo_path: str = Field(min_length=1)
    edits: list[FileEdit] = Field(min_length=1)
    allowed_paths: list[str] = Field(default_factory=list)
    max_files: int = Field(default=20, ge=1, le=100)
    max_file_bytes: int = Field(default=262_144, ge=1, le=2_097_152)
    max_total_bytes: int = Field(default=1_048_576, ge=1, le=8_388_608)


class EditFailure(BaseModel):
    """Structured validation or I/O failure for a single edit item."""

    path: str
    reason: str


class ApplyEditsOutput(BaseModel):
    """Result of an all-or-nothing batch edit operation."""

    applied: bool
    modified_files: list[str] = Field(default_factory=list)
    created_files: list[str] = Field(default_factory=list)
    bytes_written: int = Field(default=0, ge=0)
    failures: list[EditFailure] = Field(default_factory=list)


def _validate_writable_repo_path(repo_root: Path, relative_path: str) -> tuple[Path, str]:
    """Validate that `relative_path` is strictly inside `repo_root`, non-git, non-sensitive,
    and traverses/targets zero symlinks.
    """
    if not relative_path or "\x00" in relative_path:
        raise PathTraversalError("Path must be non-empty and must not contain null bytes")
    stripped = relative_path.strip()
    if not stripped or stripped != relative_path:
        raise PathTraversalError("Path must not be empty or have surrounding whitespace")
    if stripped.startswith(("/", "\\")) or (len(stripped) >= 2 and stripped[1] == ":"):
        raise PathTraversalError(f"Absolute paths are forbidden: {relative_path!r}")
    if "\\" in stripped:
        raise PathTraversalError(f"Backslashes are forbidden: {relative_path!r}")

    posix_parts = [p for p in stripped.split("/") if p not in {"", "."}]
    if not posix_parts:
        raise PathTraversalError("Path must resolve to a file inside workspace")
    if any(part == ".." for part in posix_parts):
        raise PathTraversalError(f"Path traversal ('..') is forbidden: {relative_path!r}")
    if any(part.lower() == ".git" for part in posix_parts):
        raise PathTraversalError(f".git paths are forbidden: {relative_path!r}")

    resolved_root = repo_root.resolve()
    current = resolved_root
    for segment in posix_parts:
        current = current / segment
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise PathTraversalError(f"Symlinks are forbidden for edits: {relative_path!r}")

    resolved_target = (resolved_root / Path(*posix_parts)).resolve()
    if not resolved_target.is_relative_to(resolved_root) or resolved_target == resolved_root:
        raise PathTraversalError(f"Path escapes repository workspace: {relative_path!r}")

    normalized_rel = PurePosixPath(*posix_parts).as_posix()
    if is_sensitive_path(normalized_rel):
        raise SensitiveFileAccessError(
            f"Access to sensitive file is blocked by policy: {normalized_rel!r}"
        )
    return resolved_target, normalized_rel


def _normalize_allowed_paths(repo_root: Path, allowed_paths: list[str]) -> set[str]:
    normalized: set[str] = set()
    for raw in allowed_paths:
        _, rel = _validate_writable_repo_path(repo_root, raw)
        normalized.add(rel)
    return normalized


def apply_edits(params: ApplyEditsInput) -> ApplyEditsOutput:
    """Validate and atomically apply a batch of structured file edits (all-or-nothing)."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        return ApplyEditsOutput(
            applied=False,
            failures=[EditFailure(path="", reason=f"Workspace not found: {params.repo_path!r}")],
        )

    failures: list[EditFailure] = []
    if len(params.edits) > params.max_files:
        failures.append(
            EditFailure(
                path="",
                reason=f"Batch has {len(params.edits)} files, exceeding cap of {params.max_files}",
            )
        )

    try:
        allowed_set = _normalize_allowed_paths(repo_root, params.allowed_paths)
    except ToolSecurityError as exc:
        return ApplyEditsOutput(
            applied=False,
            failures=[EditFailure(path="", reason=f"Invalid allowed_paths entry: {exc}")],
        )

    if not allowed_set:
        return ApplyEditsOutput(
            applied=False,
            failures=[EditFailure(path="", reason="allowed_paths must be non-empty")],
        )

    staged: list[tuple[FileEdit, Path, str, bytes, bytes | None]] = []
    seen_paths: set[str] = set()
    total_bytes = 0

    for edit in params.edits:
        try:
            target_path, norm_rel = _validate_writable_repo_path(repo_root, edit.path)
        except ToolSecurityError as exc:
            failures.append(EditFailure(path=edit.path, reason=str(exc)))
            continue

        if norm_rel in seen_paths:
            failures.append(EditFailure(path=norm_rel, reason="Duplicate path in edit batch"))
            continue
        seen_paths.add(norm_rel)

        if norm_rel not in allowed_set:
            failures.append(
                EditFailure(path=norm_rel, reason="Path is outside caller-supplied allowed_paths")
            )
            continue

        if target_path.suffix.lower() in _BINARY_EXTENSIONS:
            failures.append(
                EditFailure(path=norm_rel, reason="Binary file extensions are forbidden")
            )
            continue

        if edit.operation == "create":
            assert edit.content is not None
            if "\x00" in edit.content:
                failures.append(
                    EditFailure(path=norm_rel, reason="Binary content (null bytes) is forbidden")
                )
                continue
            try:
                st_existing = os.lstat(target_path)
            except FileNotFoundError:
                st_existing = None
            if st_existing is not None:
                failures.append(EditFailure(path=norm_rel, reason="Create target already exists"))
                continue
            new_bytes = edit.content.encode("utf-8")
            if len(new_bytes) > params.max_file_bytes:
                failures.append(
                    EditFailure(
                        path=norm_rel,
                        reason=(
                            f"File size ({len(new_bytes)} bytes) exceeds "
                            f"max_file_bytes ({params.max_file_bytes})"
                        ),
                    )
                )
                continue
            total_bytes += len(new_bytes)
            staged.append((edit, target_path, norm_rel, new_bytes, None))
            continue

        # operation == "modify"
        try:
            st_existing = os.lstat(target_path)
        except FileNotFoundError:
            failures.append(EditFailure(path=norm_rel, reason="Modify target does not exist"))
            continue
        if stat.S_ISLNK(st_existing.st_mode):
            failures.append(EditFailure(path=norm_rel, reason="Target must not be a symlink"))
            continue
        if not stat.S_ISREG(st_existing.st_mode):
            failures.append(EditFailure(path=norm_rel, reason="Target is not a regular file"))
            continue
        if is_binary_file(target_path):
            failures.append(EditFailure(path=norm_rel, reason="Refusing to edit binary file"))
            continue

        try:
            original_bytes = target_path.read_bytes()
            original_text = original_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            failures.append(EditFailure(path=norm_rel, reason=f"Unable to read UTF-8 text: {exc}"))
            continue

        current_text = original_text
        file_failed = False
        assert edit.replacements is not None
        for r_idx, rep in enumerate(edit.replacements):
            if "\x00" in rep.new_text or "\x00" in rep.old_text:
                failures.append(
                    EditFailure(
                        path=norm_rel,
                        reason=f"replacement[{r_idx}]: binary null bytes are forbidden",
                    )
                )
                file_failed = True
                continue
            occurrences = current_text.count(rep.old_text)
            if occurrences == 0:
                failures.append(
                    EditFailure(
                        path=norm_rel,
                        reason=f"replacement[{r_idx}]: old_text not found",
                    )
                )
                file_failed = True
                continue
            if occurrences > 1:
                failures.append(
                    EditFailure(
                        path=norm_rel,
                        reason=(
                            f"replacement[{r_idx}]: old_text matched {occurrences} times "
                            "(must match exactly once)"
                        ),
                    )
                )
                file_failed = True
                continue
            current_text = current_text.replace(rep.old_text, rep.new_text, 1)

        if file_failed:
            continue

        new_bytes = current_text.encode("utf-8")
        if len(new_bytes) > params.max_file_bytes:
            failures.append(
                EditFailure(
                    path=norm_rel,
                    reason=(
                        f"Resulting file size ({len(new_bytes)} bytes) exceeds "
                        f"max_file_bytes ({params.max_file_bytes})"
                    ),
                )
            )
            continue
        total_bytes += len(new_bytes)
        staged.append((edit, target_path, norm_rel, new_bytes, original_bytes))

    if total_bytes > params.max_total_bytes:
        failures.append(
            EditFailure(
                path="",
                reason=(
                    f"Total edit size ({total_bytes} bytes) exceeds "
                    f"max_total_bytes ({params.max_total_bytes})"
                ),
            )
        )

    if failures:
        return ApplyEditsOutput(applied=False, failures=failures)

    # Transactional write phase with deterministic rollback on any I/O failure.
    modified_snapshots: list[tuple[Path, bytes]] = []
    created_files_paths: list[Path] = []
    created_dirs: list[Path] = []
    modified_rels: list[str] = []
    created_rels: list[str] = []

    try:
        for edit, target_path, norm_rel, write_bytes, orig_snapshot in staged:
            if edit.operation == "create":
                missing_parents: list[Path] = []
                cur = target_path.parent
                while cur != repo_root and not cur.exists():
                    missing_parents.append(cur)
                    cur = cur.parent
                for parent_dir in reversed(missing_parents):
                    parent_dir.mkdir(exist_ok=False)
                    created_dirs.append(parent_dir)
                with target_path.open("wb") as handle:
                    handle.write(write_bytes)
                created_files_paths.append(target_path)
                created_rels.append(norm_rel)
            else:
                assert orig_snapshot is not None
                modified_snapshots.append((target_path, orig_snapshot))
                with target_path.open("wb") as handle:
                    handle.write(write_bytes)
                modified_rels.append(norm_rel)
    except OSError as exc:
        for path, orig in reversed(modified_snapshots):
            with contextlib.suppress(OSError):
                path.write_bytes(orig)
        for created_file in reversed(created_files_paths):
            with contextlib.suppress(OSError):
                created_file.unlink(missing_ok=True)
        for created_dir in reversed(created_dirs):
            with contextlib.suppress(OSError):
                created_dir.rmdir()
        return ApplyEditsOutput(
            applied=False,
            failures=[EditFailure(path="", reason=f"Write failed and batch rolled back: {exc}")],
        )

    return ApplyEditsOutput(
        applied=True,
        modified_files=modified_rels,
        created_files=created_rels,
        bytes_written=total_bytes,
        failures=[],
    )
