from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EditOperation = Literal["modify", "create"]


class _StrictCodingModel(BaseModel):
    """Base model forbidding extra fields for strict coding and artifact schemas."""

    model_config = ConfigDict(extra="forbid")


class TextReplacement(_StrictCodingModel):
    """Single exact-match text replacement within an existing file."""

    old_text: str = Field(min_length=1)
    new_text: str


class FileEdit(_StrictCodingModel):
    """Structured per-file edit operation (modify or create)."""

    path: str = Field(min_length=1)
    operation: EditOperation
    replacements: list[TextReplacement] | None = None
    content: str | None = None

    @field_validator("path")
    @classmethod
    def _validate_relative_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped or "\x00" in stripped:
            raise ValueError("path must be a non-empty relative path without null bytes")
        if stripped.startswith(("/", "\\")) or (len(stripped) >= 2 and stripped[1] == ":"):
            raise ValueError("path must be relative to the repository root")
        normalized = stripped.replace("\\", "/")
        if ".." in PurePosixPath(normalized).parts:
            raise ValueError("path must not contain '..' traversal segments")
        return stripped

    @model_validator(mode="after")
    def _validate_operation_fields(self) -> FileEdit:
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


class GeneratedEditsBatch(_StrictCodingModel):
    """Structured edit batch emitted by the coding LLM."""

    edits: list[FileEdit] = Field(min_length=1)
    summary: str = Field(min_length=1)


class CodeDiffFileStat(_StrictCodingModel):
    """Per-file diff line counts."""

    path: str = Field(min_length=1)
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    status: str = Field(default="modified", min_length=1)


class CodeEditsArtifactMetadata(_StrictCodingModel):
    """Metadata stored for a `code_edits` Artifact."""

    edits: list[FileEdit]
    summary: str
    modified_files: list[str] = Field(default_factory=list)
    created_files: list[str] = Field(default_factory=list)
    bytes_written: int = Field(default=0, ge=0)
    retry_count: int = Field(default=0, ge=0)
    content_hash: str = Field(min_length=64, max_length=64)


class CodeDiffArtifactMetadata(_StrictCodingModel):
    """Metadata stored for a `code_diff` Artifact."""

    base_sha: str = Field(min_length=40, max_length=40)
    branch_name: str = Field(min_length=1)
    files_changed: int = Field(ge=0)
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    files: list[CodeDiffFileStat] = Field(default_factory=list)
    diff_text: str
    truncated: bool = False
    content_hash: str = Field(min_length=64, max_length=64)


class StaticCheckEntry(_StrictCodingModel):
    """Execution result for a single deterministic static check command."""

    command: str = Field(min_length=1)
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = Field(ge=0.0)
    timed_out: bool = False
    oom_killed: bool = False
    truncated: bool = False


class StaticCheckReport(_StrictCodingModel):
    """Metadata stored for a `static_check_report` Artifact."""

    passed: bool
    checks: list[StaticCheckEntry] = Field(default_factory=list)
    changed_python_files: list[str] = Field(default_factory=list)
    content_hash: str = Field(min_length=64, max_length=64)


def compute_canonical_hash(payload: BaseModel | dict[str, Any] | list[Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    data = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    canonical = json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
