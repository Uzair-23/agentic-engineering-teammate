from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
)
from checkout.service import CheckoutReport
from langgraph.checkpoint.memory import MemorySaver
from pydantic import SecretStr
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeEditsArtifactMetadata,
    CodeEvidence,
    FileEdit,
    GeneratedEditsBatch,
    ImplementationPlan,
    InvestigationFact,
    InvestigationHypothesis,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    RelevantFile,
    StaticCheckReport,
    TextReplacement,
)

from core.config import WorkerSettings
from graphs.coding import build_coding_nodes
from graphs.investigation import (
    resume_plan_approval_pipeline,
    run_stage_b_investigation_pipeline,
)
from llm import InMemoryDailyQuotaStore, LLMResponse, LLMRouter, LLMUsage
from llm.base import LLMProvider, LLMRequest
from prompts.investigation import IssueUnderstandingOutput, LLMInvestigationDraft
from tools.sandbox_client import SandboxClient
from worker.audit import AuditRecorder
from worker.runner import (
    WorkerExecutionContext,
    WorkerStageError,
    cancel_flag_key,
    run_investigation_async,
    run_resume_async,
)

BASE_SHA = "a" * 40


class _InMemoryRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        _ = ex
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    async def eval(self, *_args: Any) -> int:
        return 1

    async def aclose(self) -> None:
        return None


class _CodingTestDB:
    """In-memory ORM store tailored for Phase 4 -> Phase 5 Stage B tests."""

    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        repository: Repository,
        installation: GitHubInstallation,
        snapshot_artifact: Artifact,
    ) -> None:
        self.task = task
        self.run = run
        self.repository = repository
        self.installation = installation
        self.artifacts: dict[uuid.UUID, Artifact] = {snapshot_artifact.id: snapshot_artifact}
        self.approvals: dict[uuid.UUID, Approval] = {}
        self.events: list[AgentEvent] = []
        self.tool_executions: list[ToolExecution] = []

    def session_factory(self) -> Any:
        db = self

        class _Result:
            def __init__(self, row: Any, rows: list[Any] | None = None) -> None:
                self._row = row
                self._rows = rows if rows is not None else ([] if row is None else [row])

            def scalar_one_or_none(self) -> Any:
                return self._row

            def scalar_one(self) -> Any:
                if self._row is None:
                    raise AssertionError("Expected scalar_one row, got None")
                return self._row

            def first(self) -> Any:
                return self._row

            def scalars(self) -> _Result:
                return self

            def all(self) -> list[Any]:
                return list(self._rows)

        class _Session:
            def add(self, obj: Any) -> None:
                if isinstance(obj, Artifact):
                    if obj.id is None:
                        obj.id = uuid.uuid4()
                    if obj.created_at is None:
                        obj.created_at = datetime.now(UTC)
                    db.artifacts[obj.id] = obj
                elif isinstance(obj, Approval):
                    if obj.id is None:
                        obj.id = uuid.uuid4()
                    if obj.created_at is None:
                        obj.created_at = datetime.now(UTC)
                    db.approvals[obj.id] = obj
                elif isinstance(obj, AgentEvent):
                    db.events.append(obj)
                elif isinstance(obj, ToolExecution):
                    db.tool_executions.append(obj)

            async def commit(self) -> None:
                return None

            async def execute(self, stmt: Any) -> _Result:
                compiled = stmt.compile()
                sql = str(compiled)
                params = dict(compiled.params)
                param_vals = list(params.values())

                if "FROM repositories" in sql:
                    return _Result((db.repository, db.installation))
                if "FROM tasks" in sql:
                    if sql.strip().startswith("SELECT tasks.status"):
                        return _Result(db.task.status)
                    if db.task.id in param_vals:
                        return _Result(db.task)
                    return _Result(None)
                if "FROM task_runs" in sql:
                    if db.run.id in param_vals or db.task.id in param_vals:
                        return _Result(db.run)
                    return _Result(None)
                if "FROM approvals" in sql:
                    for val in param_vals:
                        if isinstance(val, uuid.UUID) and val in db.approvals:
                            return _Result(db.approvals[val])
                    # Plan / final_review guard queries by run_id / approval_type / decision
                    matches = list(db.approvals.values())
                    if "final_review" in param_vals:
                        matches = [a for a in matches if a.approval_type == "final_review"]
                    elif "plan_approval" in param_vals:
                        matches = [a for a in matches if a.approval_type == "plan_approval"]
                    if "approved" in param_vals:
                        matches = [a for a in matches if a.decision == "approved"]
                    elif "pending" in param_vals:
                        matches = [a for a in matches if a.status == "pending"]
                    matches.sort(
                        key=lambda a: (
                            a.decided_at or a.created_at or datetime.min.replace(tzinfo=UTC)
                        ),
                        reverse=True,
                    )
                    return _Result(matches[0] if matches else None)
                if "FROM artifacts" in sql:
                    for val in param_vals:
                        if isinstance(val, uuid.UUID) and val in db.artifacts:
                            return _Result(db.artifacts[val])
                    for art_type in (
                        "implementation_plan",
                        "investigation_report",
                        "issue_snapshot",
                        "test_baseline",
                        "code_edits",
                        "code_diff",
                        "test_run",
                    ):
                        if art_type in param_vals:
                            matching = [
                                a for a in db.artifacts.values() if a.artifact_type == art_type
                            ]
                            matching.sort(key=lambda a: a.created_at, reverse="DESC" in sql)
                            return _Result(matching[0] if matching else None, matching)
                    return _Result(None, [])
                return _Result(None)

        @asynccontextmanager
        async def _factory() -> AsyncIterator[_Session]:
            yield _Session()

        return _factory


class _ScriptedLLMProvider(LLMProvider):
    provider_name = "groq"

    def __init__(self, payloads: list[Any]) -> None:
        self._payloads = list(payloads)
        self.requests: list[LLMRequest] = []

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._payloads:
            raise AssertionError(f"Unexpected LLM call for node={request.node}")
        payload = self._payloads.pop(0)
        if callable(payload):
            payload = payload(request)
        raw_text = (
            payload.model_dump_json() if hasattr(payload, "model_dump_json") else str(payload)
        )
        return LLMResponse(
            text=raw_text,
            parsed=payload,
            usage=LLMUsage(
                input_tokens=400, output_tokens=150, reasoning_tokens=50, total_tokens=550
            ),
            latency_ms=10.0,
            provider=self.provider_name,
            model="openai/gpt-oss-120b",
            finish_reason="stop",
        )


class _DummyGH:
    async def get_installation_token(self, installation_id: int) -> Any:
        _ = installation_id
        raise AssertionError("Not used")

    async def get_repository(self, installation_id: int, owner: str, name: str) -> Any:
        _ = (installation_id, owner, name)
        raise AssertionError("Not used")

    async def aclose(self) -> None:
        return None


class _MockSandboxServer:
    """Stateful fake sandbox-manager backing httpx.MockTransport."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files: dict[str, str] = dict(
            files
            if files is not None
            else {
                "app/calc.py": ("def subtract(a: int, b: int) -> int:\n    return a + b\n"),
                "tests/test_calc.py": (
                    "from app.calc import subtract\n\n\n"
                    "def test_subtract() -> None:\n"
                    "    assert subtract(5, 3) == 2\n"
                ),
            }
        )
        self.initial_files: dict[str, str] = dict(self.files)
        self.create_calls: list[dict[str, Any]] = []
        self.destroy_calls: list[str] = []
        self.apply_calls: list[dict[str, Any]] = []
        self.exec_commands: list[str] = []
        self.active_sandboxes: set[str] = set()
        self.apply_failures_before_success = 0
        self.always_fail_apply = False
        self.diff_text_override: str | None = None
        self.fail_ruff_check = False
        self.raise_timeout_in_exec = False

    def build_transport(self) -> httpx.MockTransport:
        server = self

        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method

            if method == "POST" and path == "/v1/sandboxes":
                body = json.loads(request.content.decode("utf-8"))
                run_id = str(body["run_id"])
                server.create_calls.append(body)
                server.active_sandboxes.add(run_id)
                return httpx.Response(
                    200,
                    json={
                        "run_id": run_id,
                        "task_id": body["task_id"],
                        "branch_name": f"agent/t-{run_id[:8]}",
                        "base_sha": body["base_sha"],
                        "status": "running",
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                )

            parts = path.strip("/").split("/")
            # /v1/sandboxes/{run_id} or /v1/sandboxes/{run_id}/{op}
            run_id = parts[2]

            if method == "GET" and len(parts) == 3:
                if run_id not in server.active_sandboxes:
                    return httpx.Response(
                        404,
                        json={"error_code": "SANDBOX_NOT_FOUND", "message": "not found"},
                    )
                return httpx.Response(
                    200,
                    json={
                        "run_id": run_id,
                        "task_id": "task-1",
                        "branch_name": f"agent/t-{run_id[:8]}",
                        "base_sha": BASE_SHA,
                        "status": "running",
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                )

            if method == "DELETE" and len(parts) == 3:
                existed = run_id in server.active_sandboxes
                server.active_sandboxes.discard(run_id)
                server.destroy_calls.append(run_id)
                return httpx.Response(200, json={"destroyed": existed})

            op = parts[3]
            if op == "list-files":
                return httpx.Response(
                    200,
                    json={
                        "files": [
                            {"path": p, "size_bytes": len(content.encode("utf-8"))}
                            for p, content in sorted(server.files.items())
                        ],
                        "total_scanned": len(server.files),
                        "truncated": False,
                        "commit_sha": BASE_SHA,
                    },
                )

            if op == "read-file":
                body = json.loads(request.content.decode("utf-8"))
                rel_path = str(body["relative_path"])
                if rel_path not in server.files:
                    return httpx.Response(
                        404, json={"error_code": "FILE_NOT_FOUND", "message": rel_path}
                    )
                lines = server.files[rel_path].splitlines(keepends=True)
                total = max(1, len(lines))
                start_line = max(1, int(body.get("start_line") or 1))
                end_line = min(total, int(body.get("end_line") or total))
                sliced = "".join(lines[start_line - 1 : end_line])
                return httpx.Response(
                    200,
                    json={
                        "path": rel_path,
                        "start_line": start_line,
                        "end_line": end_line,
                        "total_lines": total,
                        "content": sliced,
                        "bytes_read": len(sliced.encode("utf-8")),
                        "truncated": False,
                    },
                )

            if op == "apply-edits":
                body = json.loads(request.content.decode("utf-8"))
                server.apply_calls.append(body)
                if server.always_fail_apply or server.apply_failures_before_success > 0:
                    if server.apply_failures_before_success > 0:
                        server.apply_failures_before_success -= 1
                    return httpx.Response(
                        422,
                        json={
                            "error_code": "EDIT_FAILED",
                            "message": "Edit application failed cleanly",
                            "details": [
                                {
                                    "path": "app/calc.py",
                                    "reason": "old_text was ambiguous or not found cleanly",
                                }
                            ],
                        },
                    )
                modified: list[str] = []
                created: list[str] = []
                for edit in body["edits"]:
                    rel = edit["path"]
                    if edit["operation"] == "create":
                        server.files[rel] = edit["content"]
                        created.append(rel)
                    else:
                        text = server.files[rel]
                        for rep in edit["replacements"]:
                            assert text.count(rep["old_text"]) == 1
                            text = text.replace(rep["old_text"], rep["new_text"], 1)
                        server.files[rel] = text
                        modified.append(rel)
                return httpx.Response(
                    200,
                    json={
                        "applied": True,
                        "modified_files": modified,
                        "created_files": created,
                        "bytes_written": 64,
                        "failures": [],
                    },
                )

            if op == "diff":
                changed_files = [
                    p
                    for p, content in server.files.items()
                    if server.initial_files.get(p) != content
                ]
                diff_text = (
                    server.diff_text_override
                    if server.diff_text_override is not None
                    else (
                        "diff --git a/app/calc.py b/app/calc.py\n"
                        "--- a/app/calc.py\n"
                        "+++ b/app/calc.py\n"
                        "@@ -1,2 +1,2 @@\n"
                        " def subtract(a: int, b: int) -> int:\n"
                        "-    return a + b\n"
                        "+    return a - b\n"
                    )
                )
                return httpx.Response(
                    200,
                    json={
                        "base_sha": BASE_SHA,
                        "branch_name": f"agent/t-{run_id[:8]}",
                        "files_changed": len(changed_files) or 1,
                        "insertions": 1,
                        "deletions": 1,
                        "files": [
                            {
                                "path": p,
                                "insertions": 1,
                                "deletions": 1,
                                "status": "modified" if p in server.initial_files else "added",
                            }
                            for p in (changed_files or ["app/calc.py"])
                        ],
                        "diff_text": diff_text,
                        "truncated": False,
                    },
                )

            if op == "exec":
                body = json.loads(request.content.decode("utf-8"))
                cmd = str(body["command"])
                server.exec_commands.append(cmd)
                if server.raise_timeout_in_exec:
                    server.active_sandboxes.discard(run_id)
                    return httpx.Response(
                        408,
                        json={"error_code": "SANDBOX_TIMEOUT", "message": "Command timed out"},
                    )
                exit_code = 1 if (server.fail_ruff_check and cmd.startswith("ruff check")) else 0
                stdout = "E501 bad lint" if exit_code != 0 else "ok"
                return httpx.Response(
                    200,
                    json={
                        "command": cmd,
                        "argv": cmd.split(),
                        "exit_code": exit_code,
                        "stdout": stdout,
                        "stderr": "",
                        "duration_ms": 15.0,
                        "oom_killed": False,
                        "timed_out": False,
                        "sandbox_destroyed": False,
                        "truncated": False,
                        "resource_usage": {"memory_usage_bytes": 1024, "pids_current": 1},
                    },
                )

            raise AssertionError(f"Unhandled sandbox request: {method} {path}")

        return httpx.MockTransport(_handler)


def _seed_db(files_to_change: list[str] | None = None) -> tuple[Task, TaskRun, _CodingTestDB]:
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    inst_id = uuid.uuid4()
    snap_id = uuid.uuid4()

    task = Task(
        id=task_id,
        repository_id=repo_id,
        issue_number=99,
        status=TaskStatus.QUEUED,
        current_stage="queued",
        created_by=user_id,
        idempotency_key=f"idem-{task_id}",
    )
    run = TaskRun(
        id=run_id,
        task_id=task_id,
        status=TaskStatus.QUEUED,
    )
    repo = Repository(
        id=repo_id,
        installation_id=inst_id,
        github_repo_id=99,
        owner="acme",
        name="repo",
        default_branch="main",
    )
    inst = GitHubInstallation(
        id=inst_id,
        user_id=user_id,
        installation_id=123456,
        permissions={"contents": "read", "issues": "read"},
    )
    snapshot = Artifact(
        id=snap_id,
        run_id=run_id,
        artifact_type="issue_snapshot",
        storage_key=f"db://task-runs/{run_id}/issue_snapshot.json",
        artifact_metadata={
            "untrusted": True,
            "issue_number": 99,
            "title": "Fix subtract",
            "body": "subtract adds instead",
            "labels": ["bug"],
            "comments": [],
        },
        created_at=datetime.now(UTC),
    )
    _ = files_to_change
    db = _CodingTestDB(
        task=task,
        run=run,
        repository=repo,
        installation=inst,
        snapshot_artifact=snapshot,
    )
    return task, run, db


def _make_settings(tmp_path: Path, **overrides: Any) -> WorkerSettings:
    defaults: dict[str, Any] = {
        "GROQ_API_KEY": SecretStr("gsk-dummy-test-key-000000"),
        "LLM_PRIMARY_PROVIDER": "groq",
        "LLM_PRIMARY_MODEL": "openai/gpt-oss-120b",
        "LLM_PRIMARY_RPM": 30,
        "LLM_PRIMARY_RPD": 1000,
        "LLM_PRIMARY_TPM": 8000,
        "LLM_PRIMARY_TPD": 200000,
        "LLM_PRIMARY_MAX_COMPLETION_TOKENS": 2000,
        "LLM_FALLBACK_PROVIDER": "groq",
        "LLM_FALLBACK_MODEL": "openai/gpt-oss-20b",
        "LLM_FALLBACK_ENABLED": False,
        "LLM_FALLBACK_RPM": 30,
        "LLM_FALLBACK_RPD": 1000,
        "LLM_FALLBACK_TPM": 8000,
        "LLM_FALLBACK_TPD": 200000,
        "LLM_FALLBACK_MAX_COMPLETION_TOKENS": 2000,
        "LLM_MAX_REQUEST_TOKENS": 6000,
        "TASK_TOKEN_BUDGET": 30000,
        "LLM_REQUEST_TIMEOUT_SECONDS": 60.0,
        "CHECKOUT_WORKSPACE_ROOT": tmp_path / "work",
        "SANDBOX_MANAGER_URL": "http://sandbox-manager:8090",
        "SANDBOX_API_TOKEN": "test-sandbox-token-12345",
        "CODING_MIN_OLD_TEXT_CHARS": 8,
    }
    defaults.update(overrides)
    return WorkerSettings(**defaults)


def _make_fake_checkout(tmp_path: Path, commit_sha: str = BASE_SHA) -> Any:
    def _write_repo(workspace: Path) -> None:
        (workspace / "app").mkdir(parents=True, exist_ok=True)
        (workspace / "tests").mkdir(parents=True, exist_ok=True)
        (workspace / "pyproject.toml").write_text(
            "[project]\nname = 'calc'\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
            encoding="utf-8",
        )
        (workspace / "app" / "calc.py").write_text(
            "def subtract(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (workspace / "tests" / "test_calc.py").write_text(
            "from app.calc import subtract\n\n\n"
            "def test_subtract() -> None:\n"
            "    assert subtract(5, 3) == 2\n",
            encoding="utf-8",
        )

    async def _fake_checkout(
        _gh: Any,
        *,
        installation_id: int,
        owner: str,
        name: str,
        workspace_root: Path,
        repo_max_size_mb: int,
        repo_max_file_count: int,
        timeout_seconds: float,
        unique_id: str,
    ) -> CheckoutReport:
        _ = (installation_id, owner, name, repo_max_size_mb, repo_max_file_count, timeout_seconds)
        target = workspace_root / unique_id / "repo"
        _write_repo(target)
        return CheckoutReport(
            commit_sha=commit_sha,
            default_branch="main",
            file_count=3,
            size_bytes=200,
            detected_markers=["pyproject.toml"],
            detected_language="python",
            workspace_path=str(target),
        )

    return _fake_checkout


def _understanding() -> IssueUnderstandingOutput:
    return IssueUnderstandingOutput(
        issue_summary="subtract adds instead of subtracting",
        identifiers=["subtract"],
        filenames=["calc.py"],
    )


def _draft() -> LLMInvestigationDraft:
    return LLMInvestigationDraft(
        outcome="investigated",
        issue_summary="subtract adds a + b instead of a - b",
        relevant_files=[RelevantFile(path="app/calc.py", reason="Wrong arithmetic operator")],
        facts=[InvestigationFact(statement="Line 2 returns a + b", evidence_ids=["ev-1"])],
        hypotheses=[
            InvestigationHypothesis(
                description="Replace + with -", confidence=0.95, evidence_ids=["ev-1"]
            )
        ],
        evidence=[
            CodeEvidence(
                id="ev-1",
                path="app/calc.py",
                start_line=1,
                end_line=2,
                snippet="def subtract(a: int, b: int) -> int:\n    return a + b",
            )
        ],
        recommended_next_step="Replace a + b with a - b in app/calc.py",
    )


def _plan() -> ImplementationPlan:
    return ImplementationPlan(
        objective="Fix subtract operator",
        summary="Change a + b to a - b in app/calc.py",
        steps=[
            PlanStep(
                id="s1",
                type="modify",
                description="Fix return operator in app/calc.py",
                files=["app/calc.py"],
            ),
            PlanStep(
                id="s2",
                type="test",
                description="Verify tests/test_calc.py passes",
                files=["tests/test_calc.py"],
            ),
        ],
        files_to_change=[
            PlanFileChange(path="app/calc.py", change="modify", reason="Fix operator")
        ],
        tests=[
            PlanTest(
                path="tests/test_calc.py",
                action="update",
                description="Verify subtract test",
            )
        ],
        test_commands=["pytest tests/test_calc.py"],
        risks=[PlanRisk(description="Regression", mitigation="Run test_calc.py")],
        assumptions=["Integer args"],
    )


def _valid_edits_batch() -> GeneratedEditsBatch:
    return GeneratedEditsBatch(
        summary="Replace a + b with a - b",
        edits=[
            FileEdit(
                path="app/calc.py",
                operation="modify",
                replacements=[
                    TextReplacement(old_text="    return a + b", new_text="    return a - b")
                ],
            )
        ],
    )


def _approve_latest_plan(task: Task, db: _CodingTestDB) -> Approval:
    pending = [a for a in db.approvals.values() if a.status == "pending"]
    assert len(pending) == 1
    approval = pending[0]
    approval.decision = "approved"
    approval.status = "approved"
    approval.decided_by = task.created_by
    approval.decided_at = datetime.now(UTC)
    return approval


async def _run_up_to_approval(
    tmp_path: Path,
    *,
    llm_payloads: list[Any],
    settings: WorkerSettings | None = None,
    commit_sha: str = BASE_SHA,
) -> tuple[
    Task,
    TaskRun,
    _CodingTestDB,
    _InMemoryRedis,
    MemorySaver,
    LLMRouter,
    _ScriptedLLMProvider,
    WorkerSettings,
]:
    task, run, db = _seed_db()
    resolved_settings = settings or _make_settings(tmp_path)
    redis = _InMemoryRedis()
    saver = MemorySaver()
    provider = _ScriptedLLMProvider([_understanding(), _draft(), _plan(), *llm_payloads])
    router = LLMRouter(
        resolved_settings,
        primary_provider=provider,
        daily_quota_store=InMemoryDailyQuotaStore(),
    )

    stage = await run_investigation_async(
        str(task.id),
        str(run.id),
        settings=resolved_settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path, commit_sha=commit_sha),
        cleanup_fn=lambda *_args, **_kw: None,
        router=router,
        pipeline_fn=lambda ctx: run_stage_b_investigation_pipeline(ctx, checkpointer=saver),
    )
    assert stage == "await_plan_approval"
    return task, run, db, redis, saver, router, provider, resolved_settings


def _build_sandbox_client(
    db: _CodingTestDB, run: TaskRun, server: _MockSandboxServer
) -> SandboxClient:
    return SandboxClient(
        "http://sandbox-manager:8090",
        "test-sandbox-token-12345",
        audit=AuditRecorder(db.session_factory()),
        db_run_id=run.id,
        transport=server.build_transport(),
    )


@pytest.mark.asyncio
async def test_coding_happy_path_after_plan_approval(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "coding_complete"
    assert task.status == TaskStatus.CODING
    assert task.current_stage == "coding_complete"
    assert not server.active_sandboxes
    assert len(server.create_calls) == 1
    assert len(server.destroy_calls) == 1

    # Verify approval guard recorded before sandbox_created
    event_types = [e.event_type for e in db.events]
    assert "plan_approval_verified" in event_types
    for required_ev in (
        "sandbox_created",
        "edits_generated",
        "edits_applied",
        "diff_inspected",
        "static_checks_completed",
        "sandbox_destroyed",
    ):
        assert required_ev in event_types
    assert event_types.index("plan_approval_verified") < event_types.index("sandbox_created")

    # Verify reasoning_effort="medium" on generate_edits call (4th LLM request)
    coding_reqs = [r for r in provider.requests if r.node.startswith("generate_edits")]
    assert len(coding_reqs) == 1
    assert coding_reqs[0].reasoning_effort == "medium"

    # Verify 3 hashed coding artifacts stored
    by_type = {a.artifact_type: a for a in db.artifacts.values()}
    assert "code_edits" in by_type
    assert "code_diff" in by_type
    assert "static_check_report" in by_type
    edits_meta = CodeEditsArtifactMetadata.model_validate(by_type["code_edits"].artifact_metadata)
    diff_meta = CodeDiffArtifactMetadata.model_validate(by_type["code_diff"].artifact_metadata)
    check_meta = StaticCheckReport.model_validate(by_type["static_check_report"].artifact_metadata)
    assert len(edits_meta.content_hash) == 64
    assert len(diff_meta.content_hash) == 64
    assert len(check_meta.content_hash) == 64
    assert check_meta.passed is True

    # Verify ToolExecution rows recorded for sandbox tool calls
    tool_names = {t.tool_name for t in db.tool_executions}
    assert {
        "list_workspace_files",
        "read_workspace_file",
        "apply_patch",
        "get_git_diff",
        "run_allowed_command",
    }.issubset(tool_names)


@pytest.mark.asyncio
async def test_coding_scope_violation_fails_and_destroys_sandbox(tmp_path: Path) -> None:
    bad_batch = GeneratedEditsBatch(
        summary="Touch unrelated file",
        edits=[
            FileEdit(
                path="app/unapproved.py",
                operation="create",
                content="X = 1\n",
            )
        ],
    )
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[bad_batch]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "failed"
    assert task.status == TaskStatus.FAILED
    assert task.failure_reason == "SCOPE_VIOLATION"
    assert server.apply_calls == []
    assert not server.active_sandboxes
    assert len(server.destroy_calls) == 1


@pytest.mark.asyncio
async def test_coding_ambiguous_old_text_retries_once_then_succeeds(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch(), _valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    server.apply_failures_before_success = 1
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "coding_complete"
    assert len(server.apply_calls) == 2
    coding_reqs = [r for r in provider.requests if r.node.startswith("generate_edits")]
    assert len(coding_reqs) == 2
    assert "SANDBOX_EDIT_FEEDBACK" in coding_reqs[1].user_message
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_coding_ambiguous_old_text_fails_after_one_retry(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch(), _valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    server.always_fail_apply = True
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "failed"
    assert task.failure_reason == "EDIT_APPLY_FAILED"
    assert len(server.apply_calls) == 2
    coding_reqs = [r for r in provider.requests if r.node.startswith("generate_edits")]
    assert len(coding_reqs) == 2
    assert not server.active_sandboxes
    assert len(server.destroy_calls) == 1


@pytest.mark.asyncio
async def test_coding_secret_in_diff_fails_with_secret_detected(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    server.diff_text_override = (
        "diff --git a/app/calc.py b/app/calc.py\n"
        "--- a/app/calc.py\n"
        "+++ b/app/calc.py\n"
        "@@ -1,2 +1,3 @@\n"
        " def subtract(a: int, b: int) -> int:\n"
        '+    token = "ghp_1234567890abcdef1234567890abcdef1234"\n'
        "     return a - b\n"
    )
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "failed"
    assert task.failure_reason == "SECRET_DETECTED"
    assert not server.active_sandboxes
    assert len(server.destroy_calls) == 1


@pytest.mark.asyncio
async def test_coding_static_check_failure_recorded_without_looping(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    server.fail_ruff_check = True
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "coding_complete"
    # Phase 5 does NOT trigger a repair loop on static check failure
    coding_reqs = [r for r in provider.requests if r.node.startswith("generate_edits")]
    assert len(coding_reqs) == 1
    report_art = next(a for a in db.artifacts.values() if a.artifact_type == "static_check_report")
    report = StaticCheckReport.model_validate(report_art.artifact_metadata)
    assert report.passed is False
    assert any(c.exit_code == 1 for c in report.checks)
    assert not server.active_sandboxes


@pytest.mark.asyncio
async def test_coding_sandbox_timeout_destroys_sandbox(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    server.raise_timeout_in_exec = True
    sandbox_client = _build_sandbox_client(db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert stage == "failed"
    assert task.failure_reason == "SANDBOX_TIMEOUT"
    assert not server.active_sandboxes
    assert len(server.destroy_calls) == 1


@pytest.mark.asyncio
async def test_coding_cancellation_mid_run_destroys_sandbox(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    sandbox_client = _build_sandbox_client(db, run, server)

    async def _cancel_before_generate(node_name: str) -> None:
        if node_name == "generate_edits":
            await redis.set(cancel_flag_key(task.id), "1")

    stage = await run_resume_async(
        str(run.id),
        str(approval.id),
        settings=settings,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sandbox_client,
        on_before_node=_cancel_before_generate,
    )
    await sandbox_client.aclose()

    assert stage == "cancelled"
    assert task.status == TaskStatus.CANCELLED
    assert [r for r in provider.requests if r.node == "generate_edits"] == []
    assert not server.active_sandboxes
    assert len(server.destroy_calls) == 1


@pytest.mark.asyncio
async def test_coding_crash_and_resume_without_second_sandbox(tmp_path: Path) -> None:
    task, run, db, redis, saver, router, _provider, settings = await _run_up_to_approval(
        tmp_path, llm_payloads=[_valid_edits_batch()]
    )
    approval = _approve_latest_plan(task, db)
    server = _MockSandboxServer()
    sandbox_client = _build_sandbox_client(db, run, server)

    async def _noop_cancelled(_stage: str) -> None:
        return None

    async def _fake_checkout_unused() -> CheckoutReport:
        raise AssertionError("checkout not expected during coding")

    ctx = WorkerExecutionContext(
        settings=settings,
        task_id=task.id,
        run_id=run.id,
        repository=db.repository,
        installation=db.installation,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        audit=AuditRecorder(db.session_factory()),
        router=router,
        check_cancelled=_noop_cancelled,
        ensure_checkout=_fake_checkout_unused,
        sandbox_client=sandbox_client,
    )

    async def _crash_at_generate(node_name: str) -> None:
        if node_name == "generate_edits":
            raise RuntimeError("Simulated worker crash")

    with pytest.raises(RuntimeError, match="Simulated worker crash"):
        await resume_plan_approval_pipeline(
            ctx,
            approval_id=approval.id,
            checkpointer=saver,
            on_before_node=_crash_at_generate,
            stop_after_coding=True,
        )

    assert len(server.create_calls) == 1
    assert len(server.active_sandboxes) == 1

    # Resume from saved checkpoint without crashing
    resumed = await resume_plan_approval_pipeline(
        ctx,
        approval_id=approval.id,
        checkpointer=saver,
        stop_after_coding=True,
    )
    await sandbox_client.aclose()

    assert resumed.current_stage == "coding_complete"
    assert len(server.create_calls) == 1
    assert len(server.destroy_calls) == 0
    assert len(server.active_sandboxes) == 1


@pytest.mark.asyncio
async def test_coding_budget_exhausted_context_too_large_and_missing_base_sha(
    tmp_path: Path,
) -> None:
    # 1. Budget exhausted during generate_edits
    t1, r1, db1, redis1, saver1, _r1, _p1, _s1 = await _run_up_to_approval(
        tmp_path, llm_payloads=[]
    )
    low_budget_settings = _make_settings(tmp_path, TASK_TOKEN_BUDGET=500)
    low_budget_router = LLMRouter(
        low_budget_settings,
        primary_provider=_ScriptedLLMProvider([_valid_edits_batch()]),
        daily_quota_store=InMemoryDailyQuotaStore(),
    )
    app1 = _approve_latest_plan(t1, db1)
    srv1 = _MockSandboxServer()
    sc1 = _build_sandbox_client(db1, r1, srv1)
    st1 = await run_resume_async(
        str(r1.id),
        str(app1.id),
        settings=low_budget_settings,
        session_factory=db1.session_factory(),
        redis_client=redis1,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=low_budget_router,
        checkpointer=saver1,
        sandbox_client=sc1,
    )
    await sc1.aclose()
    assert st1 == "failed"
    assert t1.failure_reason == "BUDGET_EXHAUSTED"
    assert not srv1.active_sandboxes

    # 2. CONTEXT_TOO_LARGE when even single-file request exceeds LLM_MAX_REQUEST_TOKENS
    t2, r2, db2, redis2, saver2, router2, _p2, _s2 = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch()],
    )
    s2_tight = _make_settings(
        tmp_path,
        LLM_MAX_REQUEST_TOKENS=250,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=100,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=100,
    )
    app2 = _approve_latest_plan(t2, db2)
    srv2 = _MockSandboxServer()
    sc2 = _build_sandbox_client(db2, r2, srv2)
    st2 = await run_resume_async(
        str(r2.id),
        str(app2.id),
        settings=s2_tight,
        session_factory=db2.session_factory(),
        redis_client=redis2,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router2,
        checkpointer=saver2,
        sandbox_client=sc2,
    )
    await sc2.aclose()
    assert st2 == "failed"
    assert t2.failure_reason == "CONTEXT_TOO_LARGE"
    assert not srv2.active_sandboxes

    # 3. BASE_COMMIT_UNAVAILABLE when commit_sha is invalid
    t3, r3, db3, redis3, saver3, router3, _p3, s3 = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[],
        commit_sha="unknown",
    )
    app3 = _approve_latest_plan(t3, db3)
    srv3 = _MockSandboxServer()
    sc3 = _build_sandbox_client(db3, r3, srv3)
    st3 = await run_resume_async(
        str(r3.id),
        str(app3.id),
        settings=s3,
        session_factory=db3.session_factory(),
        redis_client=redis3,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path, commit_sha="unknown"),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router3,
        checkpointer=saver3,
        sandbox_client=sc3,
    )
    await sc3.aclose()
    assert st3 == "failed"
    assert t3.failure_reason == "BASE_COMMIT_UNAVAILABLE"
    assert srv3.create_calls == []


@pytest.mark.asyncio
async def test_coding_entry_blocks_unapproved_run(tmp_path: Path) -> None:
    task, run, db = _seed_db()
    settings = _make_settings(tmp_path)
    redis = _InMemoryRedis()
    server = _MockSandboxServer()
    sandbox_client = _build_sandbox_client(db, run, server)
    provider = _ScriptedLLMProvider([])
    router = LLMRouter(
        settings,
        primary_provider=provider,
        daily_quota_store=InMemoryDailyQuotaStore(),
    )

    async def _noop(_stage: str) -> None:
        return None

    async def _no_checkout() -> CheckoutReport:
        raise AssertionError("unused")

    ctx = WorkerExecutionContext(
        settings=settings,
        task_id=task.id,
        run_id=run.id,
        repository=db.repository,
        installation=db.installation,
        session_factory=db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        audit=AuditRecorder(db.session_factory()),
        router=router,
        check_cancelled=_noop,
        ensure_checkout=_no_checkout,
        sandbox_client=sandbox_client,
    )
    nodes = build_coding_nodes(ctx)
    with pytest.raises(WorkerStageError) as exc_info:
        await nodes["coding_entry"]({"current_stage": "planning_approved"})
    await sandbox_client.aclose()

    assert exc_info.value.failure_reason == "SCOPE_VIOLATION"
    assert server.create_calls == []
