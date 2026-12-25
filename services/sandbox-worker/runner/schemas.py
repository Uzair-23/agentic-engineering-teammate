from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from shared_schemas.testing import TestCounts, TestFailure


class ErrorResponse(BaseModel):
    """Typed JSON error envelope returned by sandbox-manager."""

    error_code: str
    message: str
    details: dict[str, Any] | list[Any] | None = None


class CreateSandboxRequest(BaseModel):
    """Request body for POST /v1/sandboxes (accepts zero Docker parameters)."""

    model_config = ConfigDict(extra="forbid")

    run_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    installation_id: int = Field(ge=1)
    owner: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    base_sha: str = Field(min_length=40, max_length=40)


class SandboxResponse(BaseModel):
    """Metadata describing a provisioned sandbox."""

    run_id: str
    task_id: str
    branch_name: str
    base_sha: str
    status: str
    created_at: datetime
    workspace_size_bytes: int | None = None


class DestroySandboxResponse(BaseModel):
    """Response for DELETE /v1/sandboxes/{run_id}."""

    run_id: str
    destroyed: bool = True


class ListFilesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_files: int = Field(default=500, ge=1, le=1000)
    max_file_bytes: int = Field(default=262_144, ge=1, le=1_048_576)


class ReadFileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative_path: str = Field(min_length=1)
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    max_lines: int = Field(default=200, ge=1, le=1000)
    max_bytes: int = Field(default=32_768, ge=1, le=262_144)

    @model_validator(mode="after")
    def _check_range(self) -> ReadFileRequest:
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError("end_line must be >= start_line")
        return self


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=256)
    fixed_strings: bool = True
    case_sensitive: bool = False
    glob: str | None = Field(default=None, max_length=128)
    max_results: int = Field(default=50, ge=1, le=200)


class EditReplacementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    old_text: str = Field(min_length=1)
    new_text: str


class FileEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    operation: Literal["modify", "create"]
    replacements: list[EditReplacementRequest] | None = None
    content: str | None = None

    @model_validator(mode="after")
    def _validate_operation(self) -> FileEditRequest:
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


class ApplyEditsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edits: list[FileEditRequest] = Field(min_length=1)
    allowed_paths: list[str] = Field(min_length=1)


class DiffFileStat(BaseModel):
    path: str
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    status: str = "modified"


class DiffResponse(BaseModel):
    base_sha: str
    branch_name: str
    files_changed: int = Field(ge=0)
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    files: list[DiffFileStat]
    diff_text: str
    truncated: bool = False


class ExecRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(min_length=1, max_length=2000)
    timeout_seconds: float | None = Field(default=None, gt=0.0)


class ResourceUsageSnapshot(BaseModel):
    memory_usage_bytes: int | None = None
    memory_limit_bytes: int | None = None
    cpu_total_usage_ns: int | None = None
    pids_current: int | None = None


class ExecResponse(BaseModel):
    command: str
    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float = Field(ge=0.0)
    oom_killed: bool = False
    timed_out: bool = False
    sandbox_destroyed: bool = False
    truncated: bool = False
    resource_usage: ResourceUsageSnapshot


TestRunnerMode = Literal["relevant", "broad", "rerun_failed"]


class RunTestsRequest(BaseModel):
    """Structured request for POST /v1/sandboxes/{run_id}/run-tests (no free-form commands)."""

    model_config = ConfigDict(extra="forbid")

    scope: list[str] | Literal["all"]
    mode: TestRunnerMode
    test_ids: list[str] | None = None
    baseline: bool = False

    @model_validator(mode="after")
    def _validate_request(self) -> RunTestsRequest:
        if isinstance(self.scope, list) and len(self.scope) == 0:
            raise ValueError("scope list must not be empty")
        if self.mode == "rerun_failed" and not self.test_ids:
            raise ValueError("test_ids must be non-empty when mode is 'rerun_failed'")
        return self


class RunTestsResponse(BaseModel):
    """Raw structured test execution response returned by sandbox-manager."""

    command: str
    argv: list[str]
    exit_code: int
    duration_s: float = Field(ge=0.0)
    oom_killed: bool = False
    timed_out: bool = False
    sandbox_destroyed: bool = False
    output_truncated: bool = False
    stdout: str = ""
    stderr: str = ""
    resource_usage: ResourceUsageSnapshot = Field(default_factory=ResourceUsageSnapshot)
    counts: TestCounts = Field(default_factory=TestCounts)
    failures: list[TestFailure] = Field(default_factory=list)
    truncated_failures_count: int = Field(default=0, ge=0)
    xml_parsed: bool = False
    diff_hash_before: str | None = None
    diff_hash_after: str | None = None


class ExportChangedFilesRequest(BaseModel):
    """Structured request for POST /v1/sandboxes/{run_id}/export-changed-files."""

    model_config = ConfigDict(extra="forbid")

    allowed_paths: list[str] = Field(min_length=1)


class ExportedFileEntry(BaseModel):
    """Single exported changed file validated against scope, type, and size caps."""

    path: str
    sha256: str
    size: int = Field(ge=0)
    content_base64: str


class ExportChangedFilesResponse(BaseModel):
    """Exported changed files and canonical diff hash for a sandbox run."""

    base_sha: str
    branch_name: str
    diff_hash: str
    total_bytes: int = Field(ge=0)
    files: list[ExportedFileEntry] = Field(default_factory=list)
