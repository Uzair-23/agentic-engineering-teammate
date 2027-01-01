from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field
from repo_tools.schemas import (
    ListRepositoryFilesOutput,
    ReadFileOutput,
    SearchCodeOutput,
)
from shared_schemas.coding import FileEdit
from shared_schemas.command_policy import CommandPolicyError, ensure_allowed_command
from shared_schemas.testing import TestCounts, TestFailure

from core.metrics import SANDBOX_DURATION_SECONDS, SANDBOX_OPERATIONS_TOTAL

if TYPE_CHECKING:
    from worker.audit import AuditRecorder

_LOGGER = structlog.get_logger("agent_worker.tools.sandbox_client")
_DEFAULT_AUDIT_MAX_CHARS = 1024


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


class SandboxClientError(RuntimeError):
    """Typed error raised when a sandbox-manager call fails."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "SANDBOX_ERROR",
        status_code: int | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.details = details


class SandboxTimeoutError(SandboxClientError):
    """Raised when sandbox execution or HTTP request times out."""


class SandboxEditFailedError(SandboxClientError):
    """Raised when all-or-nothing edit application fails in the sandbox."""

    def __init__(
        self,
        message: str,
        *,
        failures: list[dict[str, Any]] | None = None,
        status_code: int | None = 422,
    ) -> None:
        super().__init__(
            message,
            error_code="EDIT_FAILED",
            status_code=status_code,
            details=failures or [],
        )
        self.failures = failures or []


class SandboxScopeViolationError(SandboxClientError):
    """Raised when a path or security policy check fails."""


class SandboxWorkspaceLimitError(SandboxClientError):
    """Raised when sandbox workspace exceeds SANDBOX_MAX_WORKSPACE_MB."""


class SandboxNotFoundError(SandboxClientError):
    """Raised when a sandbox container is missing or already destroyed."""


class SandboxConflictError(SandboxClientError):
    """Raised when a sandbox with the same run_id already exists (HTTP 409)."""


class SandboxCommandPolicyError(SandboxClientError):
    """Raised when a command fails the allowlist policy."""


class SandboxUnauthorizedError(SandboxClientError):
    """Raised when sandbox-manager rejects SANDBOX_API_TOKEN."""


class SandboxUnavailableError(SandboxClientError):
    """Raised when sandbox-manager is unreachable or returns 5xx/429."""


class SandboxStateMismatchError(SandboxClientError):
    """Raised when sandbox diff hash does not match expected stored state."""


class SandboxMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")

    run_id: str
    task_id: str
    branch_name: str
    base_sha: str
    status: str
    created_at: datetime
    workspace_size_bytes: int | None = None


class EditFailureDetail(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str = ""
    reason: str


class ApplyEditsResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    applied: bool
    modified_files: list[str] = Field(default_factory=list)
    created_files: list[str] = Field(default_factory=list)
    bytes_written: int = Field(default=0, ge=0)
    failures: list[EditFailureDetail] = Field(default_factory=list)


class DiffFileEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    status: str = "modified"


class GitDiffResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_sha: str
    branch_name: str
    files_changed: int = Field(ge=0)
    insertions: int = Field(ge=0)
    deletions: int = Field(ge=0)
    files: list[DiffFileEntry] = Field(default_factory=list)
    diff_text: str
    truncated: bool = False


class ResourceUsage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    memory_usage_bytes: int | None = None
    memory_limit_bytes: int | None = None
    cpu_total_usage_ns: int | None = None
    pids_current: int | None = None


class AllowedCommandResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    command: str
    argv: list[str] = Field(default_factory=list)
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = Field(ge=0.0)
    oom_killed: bool = False
    timed_out: bool = False
    sandbox_destroyed: bool = False
    truncated: bool = False
    resource_usage: ResourceUsage = Field(default_factory=ResourceUsage)


class RunTestsClientResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    command: str
    argv: list[str] = Field(default_factory=list)
    exit_code: int
    duration_s: float = Field(ge=0.0)
    oom_killed: bool = False
    timed_out: bool = False
    sandbox_destroyed: bool = False
    output_truncated: bool = False
    stdout: str = ""
    stderr: str = ""
    resource_usage: ResourceUsage = Field(default_factory=ResourceUsage)
    counts: TestCounts = Field(default_factory=TestCounts)
    failures: list[TestFailure] = Field(default_factory=list)
    truncated_failures_count: int = Field(default=0, ge=0)
    xml_parsed: bool = False
    diff_hash_before: str | None = None
    diff_hash_after: str | None = None


class ExportedFile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    sha256: str
    size: int = Field(ge=0)
    content_base64: str


class ExportChangedFilesResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_sha: str
    branch_name: str
    diff_hash: str
    total_bytes: int = Field(ge=0)
    files: list[ExportedFile] = Field(default_factory=list)


class SandboxClient:
    """Async HTTP client talking exclusively to sandbox-manager with ToolExecution audit logging."""

    def __init__(
        self,
        base_url: str,
        api_token: str,
        *,
        timeout_seconds: float = 130.0,
        audit: AuditRecorder | None = None,
        db_run_id: UUID | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_audit_output_chars: int = _DEFAULT_AUDIT_MAX_CHARS,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_token = api_token
        self._audit = audit
        self._db_run_id = db_run_id
        self._max_audit_output_chars = max_audit_output_chars
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            headers={"Authorization": f"Bearer {api_token}"},
        )

    def __repr__(self) -> str:
        return f"SandboxClient(base_url={self._base_url!r})"

    async def __aenter__(self) -> SandboxClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _audit_run_id(self, run_id: str) -> UUID | None:
        if self._db_run_id is not None:
            return self._db_run_id
        try:
            return UUID(run_id)
        except ValueError:
            return None

    async def _record_tool(
        self,
        run_id: str,
        *,
        tool_name: str,
        operation: str,
        status: str,
        duration_ms: int,
        command: str | None = None,
        target_paths: list[str] | None = None,
        stdout: str = "",
        stderr: str = "",
        exit_code: int | None = None,
        resource_usage: dict[str, Any] | None = None,
        output_truncated: bool = False,
        error_code: str | None = None,
    ) -> None:
        if self._audit is None:
            return
        resolved_run_id = self._audit_run_id(run_id)
        if resolved_run_id is None:
            return

        trunc_out, out_was_trunc = _truncate_text(stdout, self._max_audit_output_chars)
        trunc_err, err_was_trunc = _truncate_text(stderr, self._max_audit_output_chars)
        summary: dict[str, Any] = {
            "operation": operation,
            "stdout": trunc_out,
            "stderr": trunc_err,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "resource_usage": resource_usage,
            "output_truncated": bool(output_truncated or out_was_trunc or err_was_trunc),
        }
        if command is not None:
            summary["command"] = command
        if target_paths is not None:
            summary["target_paths"] = target_paths[:20]
        if error_code is not None:
            summary["error_code"] = error_code

        await self._audit.record_tool_execution(
            resolved_run_id,
            tool_name=tool_name,
            input_summary=summary,
            status=status,
            duration_ms=duration_ms,
        )

    def _map_http_error(self, response: httpx.Response) -> SandboxClientError:
        status = response.status_code
        error_code = "SANDBOX_ERROR"
        message = f"Sandbox manager returned HTTP {status}"
        details: Any = None
        try:
            payload = response.json()
            if isinstance(payload, dict):
                if isinstance(payload.get("error_code"), str):
                    error_code = payload["error_code"]
                if isinstance(payload.get("message"), str):
                    message = payload["message"]
                details = payload.get("details")
        except ValueError:
            pass

        if status == 401 or error_code == "UNAUTHORIZED":
            return SandboxUnauthorizedError(message, error_code=error_code, status_code=status)
        if error_code == "SANDBOX_NOT_FOUND" or (status == 404 and error_code != "NOT_FOUND"):
            return SandboxNotFoundError(message, error_code=error_code, status_code=status)
        if status == 409 or error_code == "SANDBOX_CONFLICT":
            return SandboxConflictError(message, error_code=error_code, status_code=status)
        if status == 408 or error_code == "SANDBOX_TIMEOUT":
            return SandboxTimeoutError(message, error_code=error_code, status_code=status)
        if status == 413 or error_code in {
            "SANDBOX_WORKSPACE_LIMIT_EXCEEDED",
            "EXPORT_LIMIT_EXCEEDED",
        }:
            return SandboxWorkspaceLimitError(message, error_code=error_code, status_code=status)
        if error_code == "EDIT_FAILED":
            failures = details if isinstance(details, list) else []
            return SandboxEditFailedError(message, failures=failures, status_code=status)
        if error_code == "COMMAND_NOT_ALLOWED":
            return SandboxCommandPolicyError(message, error_code=error_code, status_code=status)
        if error_code in {"SECURITY_ERROR", "SCOPE_VIOLATION"}:
            return SandboxScopeViolationError(message, error_code=error_code, status_code=status)
        if error_code == "SANDBOX_STATE_MISMATCH":
            return SandboxStateMismatchError(message, error_code=error_code, status_code=status)
        if status in {429, 502, 503, 504} or status >= 500:
            return SandboxUnavailableError(
                message, error_code=error_code, status_code=status, details=details
            )
        return SandboxClientError(
            message, error_code=error_code, status_code=status, details=details
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await self._http.request(method, path, json=json_body)
        except httpx.TimeoutException as exc:
            raise SandboxTimeoutError(
                "Sandbox manager request timed out",
                error_code="SANDBOX_TIMEOUT",
            ) from exc
        except httpx.RequestError as exc:
            raise SandboxUnavailableError(
                f"Sandbox manager transport error: {type(exc).__name__}",
                error_code="SANDBOX_UNAVAILABLE",
            ) from exc

        if 200 <= response.status_code < 300:
            data = response.json()
            if not isinstance(data, dict):
                raise SandboxClientError("Sandbox manager returned non-object JSON")
            return data

        raise self._map_http_error(response)

    # ------------------------------------------------------------------
    # Sandbox lifecycle operations (called by graph lifecycle nodes)
    # ------------------------------------------------------------------

    async def create_sandbox(
        self,
        *,
        run_id: str,
        task_id: str,
        installation_id: int,
        owner: str,
        name: str,
        base_sha: str,
    ) -> SandboxMetadata:
        started = time.perf_counter()
        outcome = "success"
        try:
            data = await self._request(
                "POST",
                "/v1/sandboxes",
                json_body={
                    "run_id": run_id,
                    "task_id": task_id,
                    "installation_id": installation_id,
                    "owner": owner,
                    "name": name,
                    "base_sha": base_sha,
                },
            )
            return SandboxMetadata.model_validate(data)
        except Exception:
            outcome = "error"
            raise
        finally:
            SANDBOX_OPERATIONS_TOTAL.inc(operation="create", outcome=outcome)
            SANDBOX_DURATION_SECONDS.observe(
                max(0.0, time.perf_counter() - started),
                operation="create",
                outcome=outcome,
            )

    async def get_sandbox(self, run_id: str) -> SandboxMetadata:
        data = await self._request("GET", f"/v1/sandboxes/{run_id}")
        return SandboxMetadata.model_validate(data)

    async def destroy_sandbox(self, run_id: str) -> bool:
        started = time.perf_counter()
        outcome = "success"
        try:
            data = await self._request("DELETE", f"/v1/sandboxes/{run_id}")
            return bool(data.get("destroyed", True))
        except Exception:
            outcome = "error"
            raise
        finally:
            SANDBOX_OPERATIONS_TOTAL.inc(operation="destroy", outcome=outcome)
            SANDBOX_DURATION_SECONDS.observe(
                max(0.0, time.perf_counter() - started),
                operation="destroy",
                outcome=outcome,
            )

    # ------------------------------------------------------------------
    # Exact 6 agent-facing workspace tools (no generic shell tool)
    # ------------------------------------------------------------------

    async def list_workspace_files(
        self,
        run_id: str,
        *,
        max_files: int = 500,
        max_file_bytes: int = 262_144,
    ) -> ListRepositoryFilesOutput:
        started = time.perf_counter()
        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/list-files",
                json_body={"max_files": max_files, "max_file_bytes": max_file_bytes},
            )
            out = ListRepositoryFilesOutput.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="list_workspace_files",
                operation="list_workspace_files",
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="list_workspace_files",
            operation="list_workspace_files",
            status="succeeded",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"files={len(out.files)} total_scanned={out.total_scanned}",
            exit_code=0,
            output_truncated=out.truncated,
        )
        return out

    async def read_workspace_file(
        self,
        run_id: str,
        *,
        relative_path: str,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = 200,
        max_bytes: int = 32_768,
    ) -> ReadFileOutput:
        started = time.perf_counter()
        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/read-file",
                json_body={
                    "relative_path": relative_path,
                    "start_line": start_line,
                    "end_line": end_line,
                    "max_lines": max_lines,
                    "max_bytes": max_bytes,
                },
            )
            out = ReadFileOutput.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="read_workspace_file",
                operation="read_workspace_file",
                target_paths=[relative_path],
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="read_workspace_file",
            operation="read_workspace_file",
            target_paths=[out.path],
            status="succeeded",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"lines={out.start_line}-{out.end_line} bytes={out.bytes_read}",
            exit_code=0,
            output_truncated=out.truncated,
        )
        return out

    async def search_workspace(
        self,
        run_id: str,
        *,
        query: str,
        fixed_strings: bool = True,
        case_sensitive: bool = False,
        glob: str | None = None,
        max_results: int = 50,
    ) -> SearchCodeOutput:
        started = time.perf_counter()
        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/search",
                json_body={
                    "query": query,
                    "fixed_strings": fixed_strings,
                    "case_sensitive": case_sensitive,
                    "glob": glob,
                    "max_results": max_results,
                },
            )
            out = SearchCodeOutput.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="search_workspace",
                operation="search_workspace",
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="search_workspace",
            operation="search_workspace",
            status="succeeded",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"matches={out.total_matches}",
            exit_code=0,
            output_truncated=out.truncated,
        )
        return out

    async def apply_patch(
        self,
        run_id: str,
        *,
        edits: list[FileEdit],
        allowed_paths: list[str],
    ) -> ApplyEditsResult:
        started = time.perf_counter()
        target_paths = [e.path for e in edits]
        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/apply-edits",
                json_body={
                    "edits": [e.model_dump(mode="json", exclude_none=True) for e in edits],
                    "allowed_paths": allowed_paths,
                },
            )
            out = ApplyEditsResult.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="apply_patch",
                operation="apply_patch",
                target_paths=target_paths,
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="apply_patch",
            operation="apply_patch",
            target_paths=target_paths,
            status="succeeded" if out.applied else "failed",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"modified={len(out.modified_files)} created={len(out.created_files)}",
            exit_code=0 if out.applied else 2,
        )
        return out

    async def get_git_diff(self, run_id: str) -> GitDiffResult:
        started = time.perf_counter()
        try:
            data = await self._request("POST", f"/v1/sandboxes/{run_id}/diff")
            out = GitDiffResult.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="get_git_diff",
                operation="get_git_diff",
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="get_git_diff",
            operation="get_git_diff",
            target_paths=[f.path for f in out.files],
            status="succeeded",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"files_changed={out.files_changed} +{out.insertions} -{out.deletions}",
            exit_code=0,
            output_truncated=out.truncated,
        )
        return out

    async def run_allowed_command(
        self,
        run_id: str,
        *,
        command: str,
        timeout_seconds: float | None = None,
    ) -> AllowedCommandResult:
        started = time.perf_counter()
        try:
            validation = ensure_allowed_command(command)
        except CommandPolicyError as exc:
            await self._record_tool(
                run_id,
                tool_name="run_allowed_command",
                operation="run_allowed_command",
                command=command,
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code="COMMAND_NOT_ALLOWED",
            )
            raise SandboxCommandPolicyError(
                str(exc),
                error_code="COMMAND_NOT_ALLOWED",
                status_code=422,
            ) from exc

        payload: dict[str, Any] = {"command": command}
        if timeout_seconds is not None:
            payload["timeout_seconds"] = timeout_seconds

        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/exec",
                json_body=payload,
            )
            out = AllowedCommandResult.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="run_allowed_command",
                operation="run_allowed_command",
                command=command,
                target_paths=list(validation.target_paths),
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        usage_dict = out.resource_usage.model_dump(mode="json")
        duration_ms = (
            int(out.duration_ms) if out.duration_ms else int((time.perf_counter() - started) * 1000)
        )
        if out.timed_out:
            await self._record_tool(
                run_id,
                tool_name="run_allowed_command",
                operation="run_allowed_command",
                command=command,
                target_paths=list(validation.target_paths),
                status="failed",
                duration_ms=duration_ms,
                stdout=out.stdout,
                stderr=out.stderr,
                exit_code=out.exit_code,
                resource_usage=usage_dict,
                output_truncated=out.truncated,
                error_code="SANDBOX_TIMEOUT",
            )
            raise SandboxTimeoutError(
                out.stderr or f"Sandbox command timed out: {command}",
                error_code="SANDBOX_TIMEOUT",
                status_code=408,
            )

        await self._record_tool(
            run_id,
            tool_name="run_allowed_command",
            operation="run_allowed_command",
            command=command,
            target_paths=list(validation.target_paths),
            status="succeeded" if out.exit_code == 0 else "failed",
            duration_ms=duration_ms,
            stdout=out.stdout,
            stderr=out.stderr,
            exit_code=out.exit_code,
            resource_usage=usage_dict,
            output_truncated=out.truncated,
        )
        return out

    async def run_tests(
        self,
        run_id: str,
        *,
        scope: list[str] | Literal["all"],
        mode: Literal["relevant", "broad", "rerun_failed"],
        test_ids: list[str] | None = None,
        baseline: bool = False,
    ) -> RunTestsClientResult:
        """Execute fixed-template pytest via POST /v1/sandboxes/{run_id}/run-tests."""
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "scope": scope,
            "mode": mode,
            "baseline": baseline,
        }
        if test_ids is not None:
            payload["test_ids"] = test_ids

        try:
            raw = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/run-tests",
                json_body=payload,
            )
            out = RunTestsClientResult.model_validate(raw)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="run_tests",
                operation=f"run_tests:{mode}",
                target_paths=scope if isinstance(scope, list) else None,
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        usage_dict = out.resource_usage.model_dump(mode="json")
        duration_ms = int(out.duration_s * 1000) or int((time.perf_counter() - started) * 1000)
        await self._record_tool(
            run_id,
            tool_name="run_tests",
            operation=f"run_tests:{mode}",
            command=out.command,
            target_paths=scope if isinstance(scope, list) else None,
            status="succeeded" if out.exit_code == 0 and not out.timed_out else "failed",
            duration_ms=duration_ms,
            stdout=out.stdout,
            stderr=out.stderr,
            exit_code=out.exit_code,
            resource_usage=usage_dict,
            output_truncated=out.output_truncated,
        )
        return out

    async def export_changed_files(
        self,
        run_id: str,
        *,
        allowed_paths: list[str],
    ) -> ExportChangedFilesResult:
        """Export changed files via POST /v1/sandboxes/{run_id}/export-changed-files."""
        started = time.perf_counter()
        try:
            data = await self._request(
                "POST",
                f"/v1/sandboxes/{run_id}/export-changed-files",
                json_body={"allowed_paths": allowed_paths},
            )
            out = ExportChangedFilesResult.model_validate(data)
        except SandboxClientError as exc:
            await self._record_tool(
                run_id,
                tool_name="export_changed_files",
                operation="export_changed_files",
                target_paths=allowed_paths,
                status="failed",
                duration_ms=int((time.perf_counter() - started) * 1000),
                stderr=str(exc),
                error_code=exc.error_code,
            )
            raise

        await self._record_tool(
            run_id,
            tool_name="export_changed_files",
            operation="export_changed_files",
            target_paths=[f.path for f in out.files],
            status="succeeded",
            duration_ms=int((time.perf_counter() - started) * 1000),
            stdout=f"files={len(out.files)} total_bytes={out.total_bytes}",
            exit_code=0,
        )
        return out
