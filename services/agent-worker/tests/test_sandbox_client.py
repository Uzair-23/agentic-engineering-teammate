from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from app.models import ToolExecution
from shared_schemas import (
    FileEdit,
    ImplementationPlan,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    TextReplacement,
)

from policies.edit_validation import validate_edits_before_sandbox
from tools.sandbox_client import (
    SandboxClient,
    SandboxClientError,
    SandboxCommandPolicyError,
    SandboxConflictError,
    SandboxEditFailedError,
    SandboxNotFoundError,
    SandboxScopeViolationError,
    SandboxTimeoutError,
    SandboxUnauthorizedError,
    SandboxUnavailableError,
    SandboxWorkspaceLimitError,
)
from worker.audit import AuditRecorder


class _InMemoryToolAuditDB:
    def __init__(self) -> None:
        self.rows: list[ToolExecution] = []

    def session_factory(self) -> Any:
        db = self

        class _Session:
            def add(self, obj: Any) -> None:
                if isinstance(obj, ToolExecution):
                    db.rows.append(obj)

            async def commit(self) -> None:
                return None

        @asynccontextmanager
        async def _factory() -> AsyncIterator[_Session]:
            yield _Session()

        return _factory


def _sample_plan() -> ImplementationPlan:
    return ImplementationPlan(
        objective="Fix empty slicing",
        summary="Guard empty string in slicing",
        steps=[
            PlanStep(
                id="s1", type="modify", description="Fix slicing.py", files=["src/slicing.py"]
            ),
            PlanStep(
                id="s2", type="test", description="Add tests", files=["tests/test_slicing.py"]
            ),
        ],
        files_to_change=[
            PlanFileChange(path="src/slicing.py", change="modify", reason="Guard empty string"),
        ],
        tests=[
            PlanTest(
                path="tests/test_slicing.py",
                action="add",
                description="Add regression test",
            )
        ],
        test_commands=["pytest tests/test_slicing.py"],
        risks=[PlanRisk(description="Edge behavior", mitigation="Unit test")],
        assumptions=["Empty input returns empty string"],
    )


@pytest.mark.asyncio
async def test_sandbox_client_all_six_tools_and_tool_execution_audit() -> None:
    db = _InMemoryToolAuditDB()
    audit = AuditRecorder(db.session_factory())
    run_uuid = uuid.uuid4()
    run_id = str(run_uuid)
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-sandbox-token-12345"
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/list-files"):
            return httpx.Response(
                200,
                json={
                    "files": [{"path": "src/slicing.py", "size_bytes": 120}],
                    "total_scanned": 1,
                    "truncated": False,
                    "commit_sha": "a" * 40,
                },
            )
        if request.url.path.endswith("/read-file"):
            return httpx.Response(
                200,
                json={
                    "path": "src/slicing.py",
                    "start_line": 1,
                    "end_line": 3,
                    "total_lines": 3,
                    "content": "def f():\n    return 1\n",
                    "bytes_read": 22,
                    "truncated": False,
                },
            )
        if request.url.path.endswith("/search"):
            return httpx.Response(
                200,
                json={
                    "query": "truncate",
                    "matches": [{"path": "src/slicing.py", "line_number": 1, "line_text": "def"}],
                    "total_matches": 1,
                    "truncated": False,
                },
            )
        if request.url.path.endswith("/apply-edits"):
            body = json.loads(request.content.decode("utf-8"))
            assert body["allowed_paths"] == ["src/slicing.py"]
            return httpx.Response(
                200,
                json={
                    "applied": True,
                    "modified_files": ["src/slicing.py"],
                    "created_files": [],
                    "bytes_written": 40,
                    "failures": [],
                },
            )
        if request.url.path.endswith("/diff"):
            return httpx.Response(
                200,
                json={
                    "base_sha": "a" * 40,
                    "branch_name": "agent/task1-run1",
                    "files_changed": 1,
                    "insertions": 2,
                    "deletions": 1,
                    "files": [
                        {
                            "path": "src/slicing.py",
                            "insertions": 2,
                            "deletions": 1,
                            "status": "modified",
                        }
                    ],
                    "diff_text": "+if not text:\n+    return ''\n",
                    "truncated": False,
                },
            )
        if request.url.path.endswith("/exec"):
            return httpx.Response(
                200,
                json={
                    "command": "pytest -q tests/test_slicing.py",
                    "argv": ["pytest", "-q", "tests/test_slicing.py"],
                    "exit_code": 0,
                    "stdout": "X" * 100,
                    "stderr": "W" * 80,
                    "duration_ms": 42.5,
                    "oom_killed": False,
                    "timed_out": False,
                    "sandbox_destroyed": False,
                    "truncated": False,
                    "resource_usage": {
                        "memory_usage_bytes": 10_000,
                        "memory_limit_bytes": 1_000_000,
                        "cpu_total_usage_ns": 5_000,
                        "pids_current": 1,
                    },
                },
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    async with SandboxClient(
        "http://sandbox-manager:8090",
        "test-sandbox-token-12345",
        audit=audit,
        db_run_id=run_uuid,
        transport=httpx.MockTransport(handler),
        max_audit_output_chars=32,
    ) as client:
        assert "test-sandbox-token-12345" not in repr(client)
        assert not hasattr(client, "run_shell")

        listing = await client.list_workspace_files(run_id)
        assert listing.files[0].path == "src/slicing.py"

        read_out = await client.read_workspace_file(run_id, relative_path="src/slicing.py")
        assert "def f()" in read_out.content

        search_out = await client.search_workspace(run_id, query="truncate")
        assert search_out.total_matches == 1

        patch_out = await client.apply_patch(
            run_id,
            edits=[
                FileEdit(
                    path="src/slicing.py",
                    operation="modify",
                    replacements=[TextReplacement(old_text="return text[0]", new_text="return ''")],
                )
            ],
            allowed_paths=["src/slicing.py"],
        )
        assert patch_out.applied is True

        diff_out = await client.get_git_diff(run_id)
        assert diff_out.files_changed == 1

        cmd_out = await client.run_allowed_command(
            run_id, command="pytest -q tests/test_slicing.py"
        )
        assert cmd_out.exit_code == 0

    assert len(seen_paths) == 6
    assert [row.tool_name for row in db.rows] == [
        "list_workspace_files",
        "read_workspace_file",
        "search_workspace",
        "apply_patch",
        "get_git_diff",
        "run_allowed_command",
    ]
    exec_row = db.rows[-1]
    assert exec_row.input_summary["command"] == "pytest -q tests/test_slicing.py"
    assert len(exec_row.input_summary["stdout"]) == 32
    assert len(exec_row.input_summary["stderr"]) == 32
    assert exec_row.input_summary["output_truncated"] is True
    assert exec_row.input_summary["exit_code"] == 0
    assert exec_row.input_summary["resource_usage"]["memory_usage_bytes"] == 10_000


@pytest.mark.asyncio
async def test_sandbox_client_error_mappings_and_timeout_handling() -> None:
    db = _InMemoryToolAuditDB()
    audit = AuditRecorder(db.session_factory())
    run_uuid = uuid.uuid4()
    run_id = str(run_uuid)

    responses: dict[str, httpx.Response] = {
        "/v1/sandboxes/auth/list-files": httpx.Response(
            401, json={"error_code": "UNAUTHORIZED", "message": "bad token"}
        ),
        f"/v1/sandboxes/{run_id}/read-file": httpx.Response(
            422, json={"error_code": "SECURITY_ERROR", "message": "traversal"}
        ),
        f"/v1/sandboxes/{run_id}/apply-edits": httpx.Response(
            422,
            json={
                "error_code": "EDIT_FAILED",
                "message": "no match",
                "details": [{"path": "src/slicing.py", "reason": "old_text not found"}],
            },
        ),
        f"/v1/sandboxes/{run_id}/diff": httpx.Response(
            404, json={"error_code": "SANDBOX_NOT_FOUND", "message": "gone"}
        ),
        f"/v1/sandboxes/{run_id}/search": httpx.Response(
            413, json={"error_code": "SANDBOX_WORKSPACE_LIMIT_EXCEEDED", "message": "too big"}
        ),
        f"/v1/sandboxes/{run_id}/list-files": httpx.Response(
            503, json={"error_code": "SANDBOX_UNAVAILABLE", "message": "down"}
        ),
        f"/v1/sandboxes/{run_id}/exec": httpx.Response(
            200,
            json={
                "command": "pytest -q",
                "argv": ["pytest", "-q"],
                "exit_code": 124,
                "stdout": "",
                "stderr": "timed out",
                "duration_ms": 5000.0,
                "oom_killed": False,
                "timed_out": True,
                "sandbox_destroyed": True,
                "truncated": False,
                "resource_usage": {},
            },
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sandboxes/httptimeout/list-files":
            raise httpx.ReadTimeout("timeout", request=request)
        return responses[request.url.path]

    async with SandboxClient(
        "http://sandbox-manager:8090",
        "tok",
        audit=audit,
        db_run_id=run_uuid,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(SandboxUnauthorizedError):
            await client.list_workspace_files("auth")
        with pytest.raises(SandboxScopeViolationError):
            await client.read_workspace_file(run_id, relative_path="../etc/passwd")
        with pytest.raises(SandboxEditFailedError) as edit_exc:
            await client.apply_patch(
                run_id,
                edits=[
                    FileEdit(
                        path="src/slicing.py",
                        operation="modify",
                        replacements=[TextReplacement(old_text="long enough text", new_text="x")],
                    )
                ],
                allowed_paths=["src/slicing.py"],
            )
        assert edit_exc.value.failures[0]["reason"] == "old_text not found"
        with pytest.raises(SandboxNotFoundError):
            await client.get_git_diff(run_id)
        with pytest.raises(SandboxWorkspaceLimitError):
            await client.search_workspace(run_id, query="x")
        with pytest.raises(SandboxUnavailableError):
            await client.list_workspace_files(run_id)
        with pytest.raises(SandboxTimeoutError):
            await client.list_workspace_files("httptimeout")
        with pytest.raises(SandboxCommandPolicyError):
            await client.run_allowed_command(run_id, command="bash -c 'id'")
        with pytest.raises(SandboxTimeoutError):
            await client.run_allowed_command(run_id, command="pytest -q")

    assert any(r.tool_name == "run_allowed_command" and r.status == "failed" for r in db.rows)


@pytest.mark.asyncio
async def test_sandbox_client_distinguishes_404_not_found_and_409_conflict() -> None:
    db = _InMemoryToolAuditDB()
    audit = AuditRecorder(db.session_factory())
    run_uuid = uuid.uuid4()
    run_id = str(run_uuid)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/sandboxes":
            return httpx.Response(
                409, json={"error_code": "SANDBOX_CONFLICT", "message": "already exists"}
            )
        if request.url.path == f"/v1/sandboxes/{run_id}/read-file":
            return httpx.Response(404, json={"error_code": "NOT_FOUND", "message": "missing file"})
        return httpx.Response(404, json={"error_code": "SANDBOX_NOT_FOUND", "message": "gone"})

    async with SandboxClient(
        "http://sandbox-manager:8090",
        "tok",
        audit=audit,
        db_run_id=run_uuid,
        transport=httpx.MockTransport(handler),
    ) as client:
        with pytest.raises(SandboxConflictError):
            await client.create_sandbox(
                run_id=run_id,
                task_id=str(uuid.uuid4()),
                installation_id=1,
                owner="acme",
                name="repo",
                base_sha="a" * 40,
            )
        with pytest.raises(SandboxClientError) as file_exc:
            await client.read_workspace_file(run_id, relative_path="missing.py")
        assert not isinstance(file_exc.value, SandboxNotFoundError)
        assert file_exc.value.error_code == "NOT_FOUND"


def test_validate_edits_before_sandbox_enforces_scope_denylist_and_limits() -> None:
    plan = _sample_plan()
    existing = {"src/slicing.py"}

    ok = validate_edits_before_sandbox(
        [
            FileEdit(
                path="src/slicing.py",
                operation="modify",
                replacements=[
                    TextReplacement(old_text="return text[0] + text[1:limit]", new_text="return ''")
                ],
            ),
            FileEdit(
                path="tests/test_slicing.py",
                operation="create",
                content="def test_empty() -> None:\n    assert True\n",
            ),
        ],
        approved_plan=plan,
        existing_paths=existing,
        max_files=10,
        max_replacements_per_file=5,
        max_edit_chars=5000,
        min_old_text_chars=10,
    )
    assert ok.valid is True
    assert ok.failure_reason is None

    # Scope violation: path not in approved plan
    out_of_scope = validate_edits_before_sandbox(
        [
            FileEdit(
                path="src/other.py",
                operation="modify",
                replacements=[TextReplacement(old_text="x = 1234567890", new_text="x = 2")],
            )
        ],
        approved_plan=plan,
        existing_paths={"src/slicing.py", "src/other.py"},
    )
    assert out_of_scope.valid is False
    assert out_of_scope.failure_reason == "SCOPE_VIOLATION"

    # Denylisted / traversal path -> SCOPE_VIOLATION
    denylisted = validate_edits_before_sandbox(
        [FileEdit(path=".env", operation="create", content="SECRET=1\n")],
        approved_plan=plan,
        existing_paths=existing,
    )
    assert denylisted.valid is False
    assert denylisted.failure_reason == "SCOPE_VIOLATION"

    # Minimum old_text length enforced
    short_old = validate_edits_before_sandbox(
        [
            FileEdit(
                path="src/slicing.py",
                operation="modify",
                replacements=[TextReplacement(old_text="x = 1", new_text="x = 2")],
            )
        ],
        approved_plan=plan,
        existing_paths=existing,
        min_old_text_chars=10,
    )
    assert short_old.valid is False
    assert short_old.failure_reason == "EDIT_APPLY_FAILED"

    # Create target already exists
    already_exists = validate_edits_before_sandbox(
        [FileEdit(path="tests/test_slicing.py", operation="create", content="x = 1\n")],
        approved_plan=plan,
        existing_paths={"src/slicing.py", "tests/test_slicing.py"},
    )
    assert already_exists.valid is False
    assert already_exists.failure_reason == "EDIT_APPLY_FAILED"

    # Exceeding max_files / max_edit_chars / max_replacements_per_file
    over_chars = validate_edits_before_sandbox(
        [FileEdit(path="tests/test_slicing.py", operation="create", content="A" * 100)],
        approved_plan=plan,
        existing_paths=existing,
        max_edit_chars=50,
    )
    assert over_chars.valid is False
    assert over_chars.failure_reason == "EDIT_APPLY_FAILED"
