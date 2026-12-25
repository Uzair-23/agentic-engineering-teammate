from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.models import Artifact
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    FileEdit,
    TextReplacement,
    compute_canonical_hash,
)

from tools.sandbox_client import (
    DiffFileEntry,
    GitDiffResult,
    SandboxMetadata,
    SandboxNotFoundError,
)
from tools.sandbox_recovery import ensure_sandbox


class FakeAudit:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def record_event(
        self,
        run_id: uuid.UUID,
        *,
        agent: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.append((event_type, payload))


class FakeSandboxClient:
    def __init__(self, *, alive: bool, actual_diff_text: str) -> None:
        self.alive = alive
        self.actual_diff_text = actual_diff_text
        self.created_calls: list[dict[str, Any]] = []
        self.applied_batches: list[list[FileEdit]] = []

    async def get_sandbox(self, run_id: str) -> SandboxMetadata:
        if not self.alive:
            raise SandboxNotFoundError(
                f"Sandbox {run_id} not found", error_code="SANDBOX_NOT_FOUND"
            )
        return SandboxMetadata(
            run_id=run_id,
            task_id="task-1",
            branch_name="agent/task1-run1",
            base_sha="a" * 40,
            status="running",
            created_at=datetime.now(UTC),
        )

    async def create_sandbox(self, **kwargs: Any) -> SandboxMetadata:
        self.created_calls.append(kwargs)
        self.alive = True
        return SandboxMetadata(
            run_id=kwargs["run_id"],
            task_id=kwargs["task_id"],
            branch_name="agent/task1-run1",
            base_sha=kwargs["base_sha"],
            status="running",
            created_at=datetime.now(UTC),
        )

    async def apply_patch(
        self,
        run_id: str,
        *,
        edits: list[FileEdit],
        allowed_paths: list[str],
    ) -> dict[str, Any]:
        self.applied_batches.append(edits)
        return {"applied": True}

    async def get_git_diff(self, run_id: str) -> GitDiffResult:
        return GitDiffResult(
            base_sha="a" * 40,
            branch_name="agent/task1-run1",
            files_changed=1,
            insertions=1,
            deletions=1,
            files=[DiffFileEntry(path="app/calc.py", insertions=1, deletions=1, status="modified")],
            diff_text=self.actual_diff_text,
            truncated=False,
        )


def _compute_diff_hash(diff_text: str) -> str:
    file_stats = [
        CodeDiffFileStat(path="app/calc.py", insertions=1, deletions=1, status="modified")
    ]
    return compute_canonical_hash(
        {
            "base_sha": "a" * 40,
            "branch_name": "agent/task1-run1",
            "files_changed": 1,
            "insertions": 1,
            "deletions": 1,
            "files": [s.model_dump(mode="json") for s in file_stats],
            "diff_text": diff_text,
            "truncated": False,
        }
    )


class _FakeExecuteResult:
    def __init__(self, rows: list[Artifact]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeExecuteResult:
        return self

    def all(self) -> list[Artifact]:
        return self._rows

    def scalar_one_or_none(self) -> Artifact | None:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, artifacts: list[Artifact]) -> None:
        self._artifacts = artifacts
        self._call = 0

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def execute(self, _stmt: Any) -> _FakeExecuteResult:
        self._call += 1
        if self._call == 1:
            return _FakeExecuteResult(
                [a for a in self._artifacts if a.artifact_type == "code_edits"]
            )
        diffs = [a for a in self._artifacts if a.artifact_type == "code_diff"]
        return _FakeExecuteResult(list(reversed(diffs)))


def _setup_artifacts(diff_text: str) -> tuple[Any, uuid.UUID, uuid.UUID]:
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()

    edit1 = FileEdit(
        path="app/calc.py",
        operation="modify",
        replacements=[TextReplacement(old_text="return a - b", new_text="return a + b")],
    )
    edit2 = FileEdit(
        path="tests/test_calc.py",
        operation="create",
        content="def test_add(): assert True\n",
    )

    artifacts: list[Artifact] = []
    for idx, edit in enumerate((edit1, edit2)):
        meta = CodeEditsArtifactMetadata(
            edits=[edit],
            summary=f"step {idx}",
            modified_files=[edit.path] if edit.operation == "modify" else [],
            created_files=[edit.path] if edit.operation == "create" else [],
            bytes_written=20,
            retry_count=idx,
            content_hash="h" * 64,
        )
        artifacts.append(
            Artifact(
                id=uuid.uuid4(),
                run_id=run_id,
                artifact_type="code_edits",
                storage_key=f"db://run/{idx}",
                artifact_metadata=meta.model_dump(mode="json"),
            )
        )

    diff_meta = CodeDiffArtifactMetadata(
        base_sha="a" * 40,
        branch_name="agent/task1-run1",
        files_changed=1,
        insertions=1,
        deletions=1,
        files=[CodeDiffFileStat(path="app/calc.py", insertions=1, deletions=1, status="modified")],
        diff_text=diff_text,
        truncated=False,
        content_hash=_compute_diff_hash(diff_text),
    )
    artifacts.append(
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="code_diff",
            storage_key="db://run/diff",
            artifact_metadata=diff_meta.model_dump(mode="json"),
        )
    )

    def _session_factory() -> _FakeSession:
        return _FakeSession(artifacts)

    return _session_factory, task_id, run_id


@pytest.mark.asyncio
async def test_ensure_sandbox_rematerializes_in_order_and_verifies_hash() -> None:
    expected_diff = "--- a/app/calc.py\n+++ b/app/calc.py\n+return a + b\n"
    session_factory, task_id, run_id = _setup_artifacts(expected_diff)
    sandbox = FakeSandboxClient(alive=False, actual_diff_text=expected_diff)
    audit = FakeAudit()

    ctx: Any = SimpleNamespace(
        task_id=task_id,
        run_id=run_id,
        session_factory=session_factory,
        sandbox_client=sandbox,
        installation=SimpleNamespace(installation_id=42),
        repository=SimpleNamespace(owner="octo", name="repo"),
        audit=audit,
        active_sandbox_run_id=None,
        current_stage="verification",
    )

    info = await ensure_sandbox(
        ctx,
        sandbox_run_id="sbx-1",
        base_sha="a" * 40,
        allowed_paths=["app/calc.py", "tests/test_calc.py"],
    )
    assert info.run_id == "sbx-1"
    assert len(sandbox.created_calls) == 1
    assert len(sandbox.applied_batches) == 2
    assert sandbox.applied_batches[0][0].path == "app/calc.py"
    assert sandbox.applied_batches[1][0].path == "tests/test_calc.py"
    assert ctx.active_sandbox_run_id == "sbx-1"
    assert any(ev == "sandbox_rematerialized" for ev, _ in audit.events)


@pytest.mark.asyncio
async def test_ensure_sandbox_raises_state_mismatch_on_diff_hash_mismatch() -> None:
    from worker.runner import WorkerStageError

    session_factory, task_id, run_id = _setup_artifacts("expected diff\n")
    sandbox = FakeSandboxClient(alive=False, actual_diff_text="different diff\n")
    audit = FakeAudit()

    ctx: Any = SimpleNamespace(
        task_id=task_id,
        run_id=run_id,
        session_factory=session_factory,
        sandbox_client=sandbox,
        installation=SimpleNamespace(installation_id=42),
        repository=SimpleNamespace(owner="octo", name="repo"),
        audit=audit,
        active_sandbox_run_id=None,
        current_stage="verification",
    )

    with pytest.raises(WorkerStageError) as exc_info:
        await ensure_sandbox(
            ctx,
            sandbox_run_id="sbx-1",
            base_sha="a" * 40,
            allowed_paths=["app/calc.py", "tests/test_calc.py"],
        )
    assert exc_info.value.failure_reason == "SANDBOX_STATE_MISMATCH"
