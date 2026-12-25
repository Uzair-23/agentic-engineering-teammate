from __future__ import annotations

import base64
import hashlib
import os
import stat
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from repo_tools.editing import _normalize_allowed_paths, _validate_writable_repo_path
from repo_tools.security import _BINARY_EXTENSIONS, ToolSecurityError


class ExportLimitError(ValueError):
    """Raised when exported files exceed configured count or byte caps."""


class ExportBinaryFileError(ToolSecurityError):
    """Raised when an exported file is binary or non-UTF-8."""


class ExportScopeError(ToolSecurityError):
    """Raised when an exported file path is outside the approved scope."""


class ExportFilesInput(BaseModel):
    """Input for exporting validated workspace file bytes in base64."""

    model_config = ConfigDict(extra="forbid")

    repo_path: str = Field(min_length=1)
    paths: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(min_length=1)
    max_files: int = Field(default=20, ge=1, le=100)
    max_file_bytes: int = Field(default=262_144, ge=1, le=5_242_880)
    max_total_bytes: int = Field(default=1_048_576, ge=1, le=10_485_760)


class ExportedFileItem(BaseModel):
    """Single exported file entry with sha256, byte size, and base64 payload."""

    path: str
    sha256: str
    size: int = Field(ge=0)
    content_base64: str


class ExportFilesOutput(BaseModel):
    """Result of exporting validated changed workspace files."""

    files: list[ExportedFileItem] = Field(default_factory=list)
    total_bytes: int = Field(default=0, ge=0)


def _read_regular_file_bytes(target: Path, *, max_file_bytes: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ToolSecurityError(f"Refusing to open file safely: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ToolSecurityError(f"Path is not a regular file: {target.name!r}")
        if st.st_size > max_file_bytes:
            raise ExportLimitError(
                f"File {target.name!r} size ({st.st_size} bytes) exceeds cap ({max_file_bytes})"
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_file_bytes:
                raise ExportLimitError(
                    f"File {target.name!r} exceeded max_file_bytes ({max_file_bytes})"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def export_workspace_files(params: ExportFilesInput) -> ExportFilesOutput:
    """Read validated non-binary regular workspace files within approved scope and caps."""
    repo_root = Path(params.repo_path).resolve()
    if not repo_root.is_dir():
        raise FileNotFoundError(f"Workspace not found: {params.repo_path!r}")

    if len(params.paths) > params.max_files:
        raise ExportLimitError(
            f"Changed files count ({len(params.paths)}) exceeds cap ({params.max_files})"
        )

    allowed_set = _normalize_allowed_paths(repo_root, params.allowed_paths)
    seen_paths: set[str] = set()
    exported: list[ExportedFileItem] = []
    total_bytes = 0

    for raw_path in params.paths:
        target, rel_path = _validate_writable_repo_path(repo_root, raw_path)
        if rel_path in seen_paths:
            continue
        seen_paths.add(rel_path)

        if rel_path not in allowed_set:
            raise ExportScopeError(f"Path {rel_path!r} is outside the approved plan scope")

        if target.suffix.lower() in _BINARY_EXTENSIONS:
            raise ExportBinaryFileError(f"Binary file extension is forbidden: {rel_path!r}")

        lstat = os.lstat(target)
        if stat.S_ISLNK(lstat.st_mode):
            raise ToolSecurityError(f"Symlinks are forbidden: {rel_path!r}")
        if not stat.S_ISREG(lstat.st_mode):
            raise ToolSecurityError(f"Only regular files can be exported: {rel_path!r}")

        raw_bytes = _read_regular_file_bytes(target, max_file_bytes=params.max_file_bytes)
        if b"\x00" in raw_bytes:
            raise ExportBinaryFileError(f"Binary content (NUL bytes) is forbidden: {rel_path!r}")
        try:
            raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ExportBinaryFileError(
                f"Non-UTF-8 binary content is forbidden: {rel_path!r}"
            ) from exc

        total_bytes += len(raw_bytes)
        if total_bytes > params.max_total_bytes:
            raise ExportLimitError(
                f"Total exported bytes ({total_bytes}) exceeds cap ({params.max_total_bytes})"
            )

        exported.append(
            ExportedFileItem(
                path=rel_path,
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                size=len(raw_bytes),
                content_base64=base64.b64encode(raw_bytes).decode("ascii"),
            )
        )

    return ExportFilesOutput(files=exported, total_bytes=total_bytes)
