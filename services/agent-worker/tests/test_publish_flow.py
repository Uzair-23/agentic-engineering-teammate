from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import inspect
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import (
    AgentEvent,
    Approval,
    Artifact,
    GitHubInstallation,
    PullRequest,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    ToolExecution,
)
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from github_client import GitHubClient, GitHubClientConfig
from langgraph.checkpoint.memory import MemorySaver
from pydantic import AnyHttpUrl, SecretStr
from shared_schemas import (
    CodeDiffArtifactMetadata,
    CodeDiffFileStat,
    CodeEditsArtifactMetadata,
    DeterministicPreChecks,
    FileEdit,
    ImplementationPlan,
    PlanArtifactMetadata,
    PlanFileChange,
    PlanRisk,
    PlanStep,
    PlanTest,
    PlanValidationResult,
    ReviewReport,
    TestCounts,
    TestCoverageAssessment,
    TestRunResult,
    TextReplacement,
    VerificationResult,
    compute_canonical_hash,
    compute_plan_hash,
)
from sqlalchemy.dialects import postgresql

from core.config import WorkerSettings
from graphs import publish as publish_mod
from graphs.investigation import build_investigation_graph
from graphs.publish import run_publish_sequence
from llm.rate_limit import InMemoryDailyQuotaStore
from llm.router import LLMRouter
from policies.final_review_guard import (
    FinalReviewApprovalGuardError,
    require_approved_final_review,
)
from tests.test_approval_flow import _InMemoryRedis
from tests.test_coding_graph import _DummyGH, _make_fake_checkout
from tests.test_testing_graph import _ok_test_payload, _TestingMockSandboxServer
from tests.test_verification_graph import _review_payload
from worker.audit import AuditRecorder
from worker.runner import (
    WorkerExecutionContext,
    run_resume_async,
    sweep_approvals_async,
)

_BASE_SHA = "1" * 40
_BASE_TREE_SHA = "2" * 40
_BLOB_SHA = "3" * 40
_NEW_TREE_SHA = "4" * 40
_NEW_COMMIT_SHA = "5" * 40


def _write_rsa_key(tmp_path: Path) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    p = tmp_path / "app.pem"
    p.write_text(pem, encoding="utf-8")
    return p


def _worker_settings(
    tmp_path: Path,
    *,
    write_enabled: bool = True,
    auto_retry_attempts: int = 2,
) -> WorkerSettings:
    key_path = _write_rsa_key(tmp_path)
    return WorkerSettings(
        GROQ_API_KEY=SecretStr("gsk_test"),
        LLM_PRIMARY_PROVIDER="groq",
        LLM_PRIMARY_MODEL="openai/gpt-oss-120b",
        LLM_PRIMARY_RPM=30,
        LLM_PRIMARY_RPD=1000,
        LLM_PRIMARY_TPM=8000,
        LLM_PRIMARY_TPD=200000,
        LLM_PRIMARY_MAX_COMPLETION_TOKENS=2000,
        LLM_FALLBACK_PROVIDER="groq",
        LLM_FALLBACK_MODEL="openai/gpt-oss-20b",
        LLM_FALLBACK_ENABLED=False,
        LLM_FALLBACK_RPM=30,
        LLM_FALLBACK_RPD=1000,
        LLM_FALLBACK_TPM=8000,
        LLM_FALLBACK_TPD=200000,
        LLM_FALLBACK_MAX_COMPLETION_TOKENS=2000,
        LLM_MAX_REQUEST_TOKENS=6000,
        TASK_TOKEN_BUDGET=60000,
        LLM_REQUEST_TIMEOUT_SECONDS=30.0,
        GITHUB_INTEGRATION_ENABLED=True,
        GITHUB_WRITE_ENABLED=write_enabled,
        GITHUB_APP_ID=42,
        GITHUB_APP_PRIVATE_KEY_PATH=key_path,
        PR_BRANCH_PREFIX="agent/",
        FINAL_REVIEW_TIMEOUT_MINUTES=1440,
        PR_BODY_MAX_CHARS=20000,
        PR_AUTO_RETRY_ATTEMPTS=auto_retry_attempts,
        SANDBOX_MANAGER_URL=AnyHttpUrl("http://sandbox.local"),
        SANDBOX_API_TOKEN=SecretStr("sandbox-token-123456"),
    )


class _PublishFakeDB:
    """In-memory ORM store supporting Tasks, TaskRuns, Artifacts, Approvals, and PullRequests."""

    def __init__(
        self,
        *,
        task: Task,
        run: TaskRun,
        repository: Repository,
        installation: GitHubInstallation,
        artifacts: list[Artifact] | None = None,
        approvals: list[Approval] | None = None,
    ) -> None:
        self.task = task
        self.run = run
        self.repository = repository
        self.installation = installation
        self.artifacts: dict[uuid.UUID, Artifact] = {a.id: a for a in (artifacts or [])}
        self.approvals: dict[uuid.UUID, Approval] = {a.id: a for a in (approvals or [])}
        self.pull_requests: dict[uuid.UUID, PullRequest] = {}
        self.events: list[AgentEvent] = []
        self.tool_executions: list[ToolExecution] = []
        self._pr_lock = asyncio.Lock()

    def session_factory(self) -> Any:
        db = self

        class _Session:
            async def __aenter__(self) -> _Session:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            def add(self, obj: Any) -> None:
                if getattr(obj, "id", None) is None:
                    obj.id = uuid.uuid4()
                now = datetime.now(UTC)
                if getattr(obj, "created_at", None) is None:
                    obj.created_at = now
                if hasattr(obj, "updated_at") and getattr(obj, "updated_at", None) is None:
                    obj.updated_at = now
                if isinstance(obj, AgentEvent):
                    db.events.append(obj)
                elif isinstance(obj, ToolExecution):
                    db.tool_executions.append(obj)
                elif isinstance(obj, Artifact):
                    db.artifacts[obj.id] = obj
                elif isinstance(obj, Approval):
                    db.approvals[obj.id] = obj
                elif isinstance(obj, PullRequest):
                    if obj.task_id in {p.task_id for p in db.pull_requests.values()}:
                        raise RuntimeError("Unique constraint uq_pull_requests_task_id violated")
                    db.pull_requests[obj.id] = obj

            async def commit(self) -> None:
                return None

            async def flush(self) -> None:
                return None

            async def execute(self, stmt: Any, **_kwargs: Any) -> Any:
                compiled = stmt.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
                sql = str(compiled)
                params = compiled.params

                class _Scalars:
                    def __init__(self, items: list[Any]) -> None:
                        self._items = items

                    def all(self) -> list[Any]:
                        return list(self._items)

                class _Res:
                    def __init__(
                        self,
                        scalar: Any = None,
                        row: Any = None,
                        items: list[Any] | None = None,
                    ) -> None:
                        self._scalar = scalar
                        self._row = row
                        self._items = items if items is not None else []

                    def scalar_one_or_none(self) -> Any:
                        return self._scalar

                    def scalar_one(self) -> Any:
                        if self._scalar is None:
                            raise RuntimeError(f"Expected one row for SQL: {sql}")
                        return self._scalar

                    def first(self) -> Any:
                        return self._row

                    def scalars(self) -> _Scalars:
                        return _Scalars(self._items)

                if sql.startswith("INSERT INTO pull_requests"):
                    async with db._pr_lock:
                        tid = params.get("task_id")
                        existing = next(
                            (p for p in db.pull_requests.values() if p.task_id == tid),
                            None,
                        )
                        if existing is None:
                            now = datetime.now(UTC)
                            pr_row = PullRequest(
                                id=params.get("id") or uuid.uuid4(),
                                task_id=tid,
                                run_id=params.get("run_id"),
                                repository_id=params.get("repository_id"),
                                branch_name=params.get("branch_name"),
                                base_sha=params.get("base_sha"),
                                base_branch=params.get("base_branch"),
                                publish_state=params.get("publish_state") or "PENDING",
                                attempts=params.get("attempts") or 0,
                                head_modified_externally=bool(
                                    params.get("head_modified_externally")
                                ),
                                created_at=now,
                                updated_at=now,
                            )
                            db.pull_requests[pr_row.id] = pr_row
                        return _Res()

                if "FROM pull_requests" in sql:
                    async with db._pr_lock:
                        param_vals = list(params.values())
                        matched_pr = next(
                            (
                                p
                                for p in db.pull_requests.values()
                                if p.task_id in param_vals or p.id in param_vals
                            ),
                            None,
                        )
                        return _Res(scalar=matched_pr)

                if "FROM tasks" in sql:
                    return _Res(scalar=db.task)
                if "FROM task_runs" in sql:
                    return _Res(scalar=db.run)
                if "FROM github_installations" in sql:
                    return _Res(scalar=db.installation)
                if "FROM repositories" in sql:
                    return _Res(row=(db.repository, db.installation))

                if "FROM artifacts" in sql:
                    param_vals = list(params.values())
                    arts = list(db.artifacts.values())
                    if "artifacts.id =" in sql:
                        matched = next((a for a in arts if a.id in param_vals), None)
                        return _Res(scalar=matched)
                    for art_type in (
                        "verification_result",
                        "code_diff",
                        "implementation_plan",
                        "test_run",
                        "issue_snapshot",
                    ):
                        if art_type in param_vals:
                            filtered = [a for a in arts if a.artifact_type == art_type]
                            filtered.sort(key=lambda a: (a.created_at, a.id))
                            return _Res(
                                scalar=filtered[-1] if filtered else None,
                                items=filtered,
                            )
                    return _Res(scalar=arts[-1] if arts else None, items=arts)

                if "FROM approvals" in sql:
                    param_vals = list(params.values())
                    apprs = list(db.approvals.values())
                    if "approvals.id =" in sql:
                        matched_a = next((a for a in apprs if a.id in param_vals), None)
                        return _Res(scalar=matched_a)
                    if "final_review" in param_vals:
                        apprs = [a for a in apprs if a.approval_type == "final_review"]
                    if "plan_approval" in param_vals:
                        apprs = [a for a in apprs if a.approval_type == "plan_approval"]
                    if "status = 'pending'" in sql or "status = :status_1" in sql:
                        now = datetime.now(UTC)
                        if "expires_at <=" in sql:
                            apprs = [
                                a
                                for a in apprs
                                if a.decision is None
                                and a.status == "pending"
                                and a.expires_at is not None
                                and a.expires_at <= now
                            ]
                        elif "pending" in param_vals:
                            apprs = [a for a in apprs if a.status == "pending"]
                    apprs.sort(key=lambda a: (a.created_at, a.id))
                    return _Res(scalar=apprs[-1] if apprs else None, items=apprs)

                return _Res()

        return lambda: _Session()


def _seed_ready_for_review_db(
    *,
    outcome: str = "ready_for_review",
    approved: bool = True,
    expired: bool = False,
    suspended: bool = False,
) -> tuple[_PublishFakeDB, dict[str, bytes]]:
    now = datetime.now(UTC)
    user_id = uuid.uuid4()
    inst_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    task_id = uuid.uuid4()
    run_id = uuid.uuid4()

    installation = GitHubInstallation(
        id=inst_id,
        user_id=user_id,
        installation_id=77,
        account_login="acme",
        account_type="Organization",
        permissions={"contents": "write", "pull_requests": "write"},
        suspended_at=now if suspended else None,
    )
    repository = Repository(
        id=repo_id,
        installation_id=inst_id,
        github_repo_id=101,
        owner="acme",
        name="widget",
        default_branch="main",
        language="Python",
    )
    task = Task(
        id=task_id,
        repository_id=repo_id,
        issue_number=42,
        issue_title="Fix off-by-one slice",
        status=TaskStatus.AWAITING_HUMAN_REVIEW,
        current_stage=outcome,
        created_by=user_id,
        idempotency_key="k1",
    )
    run = TaskRun(id=run_id, task_id=task_id, status=TaskStatus.AWAITING_HUMAN_REVIEW)

    plan = ImplementationPlan(
        objective="Fix off-by-one slice in app/calc.py",
        summary="Adjust slice upper bound.",
        steps=[
            PlanStep(id="s1", type="inspect", description="Inspect calc", files=["app/calc.py"]),
            PlanStep(id="s2", type="modify", description="Fix calc", files=["app/calc.py"]),
            PlanStep(id="s3", type="test", description="Run tests", files=["tests/test_calc.py"]),
        ],
        files_to_change=[
            PlanFileChange(path="app/calc.py", change="modify", reason="Fix slice"),
        ],
        tests=[
            PlanTest(path="tests/test_calc.py", action="update", description="Add test"),
        ],
        test_commands=["python -m pytest -q"],
        risks=[PlanRisk(description="Low risk", mitigation="Unit test")],
        assumptions=["Python 3.12"],
    )
    plan_meta = PlanArtifactMetadata(
        version=1,
        plan=plan,
        content_hash=compute_plan_hash(plan),
        validation=PlanValidationResult(valid=True),
        commit_sha=_BASE_SHA,
    )

    file_bytes = b"def slice_items(items):\n    return items[:2]\n"
    edits_meta = CodeEditsArtifactMetadata(
        edits=[
            FileEdit(
                path="app/calc.py",
                operation="modify",
                replacements=[
                    TextReplacement(
                        old_text="def slice_items(items):\n    return items[:1]",
                        new_text="def slice_items(items):\n    return items[:2]",
                    )
                ],
            )
        ],
        summary="Fix slice",
        modified_files=["app/calc.py"],
        content_hash="e" * 64,
    )

    file_stats = [
        CodeDiffFileStat(path="app/calc.py", insertions=1, deletions=1, status="modified")
    ]
    diff_payload = {
        "base_sha": _BASE_SHA,
        "branch_name": "agent/t1-r1",
        "files_changed": 1,
        "insertions": 1,
        "deletions": 1,
        "files": [s.model_dump(mode="json") for s in file_stats],
        "diff_text": "diff --git a/app/calc.py b/app/calc.py\n+    return items[:2]\n",
        "truncated": False,
    }
    diff_hash = compute_canonical_hash(diff_payload)
    diff_meta = CodeDiffArtifactMetadata(
        base_sha=_BASE_SHA,
        branch_name="agent/t1-r1",
        files_changed=1,
        insertions=1,
        deletions=1,
        files=file_stats,
        diff_text=str(diff_payload["diff_text"]),
        truncated=False,
        content_hash=diff_hash,
    )

    test_res = TestRunResult(
        phase="relevant",
        command="python -m pytest -q",
        exit_code=0,
        duration_s=0.3,
        counts=TestCounts(passed=3, failed=0, errors=0, skipped=0),
        classification="passed",
    )
    ver_res = VerificationResult(
        outcome=outcome,  # type: ignore[arg-type]
        reasons=[] if outcome == "ready_for_review" else ["REPAIR_LIMIT_EXCEEDED"],
        test_runs=[test_res.model_dump(mode="json")],
        repair_attempts=[],
        review_report=ReviewReport(
            matches_plan=True,
            test_coverage=TestCoverageAssessment(
                covers_reported_behavior="yes",
                cited_tests=["tests/test_calc.py"],
                reasoning="Covered",
            ),
            summary="Clean",
        ),
        pre_checks=DeterministicPreChecks(files_changed=1, insertions=1, deletions=1),
        base_sha=_BASE_SHA,
        diff_hash=diff_hash,
    )
    ver_hash = compute_canonical_hash(ver_res)

    artifacts = [
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="implementation_plan",
            storage_key="db://plan",
            artifact_metadata=plan_meta.model_dump(mode="json"),
            created_at=now,
        ),
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="code_edits",
            storage_key="db://edits",
            artifact_metadata=edits_meta.model_dump(mode="json"),
            created_at=now,
        ),
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="code_diff",
            storage_key="db://diff",
            artifact_metadata=diff_meta.model_dump(mode="json"),
            created_at=now,
        ),
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="test_run",
            storage_key="db://test",
            artifact_metadata=test_res.model_dump(mode="json"),
            created_at=now,
        ),
        Artifact(
            id=uuid.uuid4(),
            run_id=run_id,
            artifact_type="verification_result",
            storage_key="db://ver",
            artifact_metadata=ver_res.model_dump(mode="json"),
            created_at=now,
        ),
    ]

    approvals: list[Approval] = []
    if approved or expired:
        approvals.append(
            Approval(
                id=uuid.uuid4(),
                run_id=run_id,
                approval_type="final_review",
                status="approved" if approved else "pending",
                decision="approved" if approved else None,
                diff_artifact_id=artifacts[2].id,
                verification_artifact_id=artifacts[4].id,
                diff_hash=diff_hash,
                verification_result_hash=ver_hash,
                base_sha=_BASE_SHA,
                decided_by=user_id if approved else None,
                decided_at=(now - timedelta(minutes=10)) if approved else None,
                expires_at=(now - timedelta(minutes=5)) if expired else (now + timedelta(hours=24)),
                created_at=now,
                updated_at=now,
            )
        )

    db = _PublishFakeDB(
        task=task,
        run=run,
        repository=repository,
        installation=installation,
        artifacts=artifacts,
        approvals=approvals,
    )
    return db, {"app/calc.py": file_bytes}


class _MockGitHubServer:
    def __init__(
        self,
        *,
        compare_status: str = "behind",
        behind_by: int = 2,
        compare_files: list[str] | None = None,
        base_commit_missing: bool = False,
        inst_suspended: bool = False,
        ref_exists_sha: str | None = None,
        ref_commit_parents: list[str] | None = None,
        ref_commit_tree: str | None = None,
        existing_prs: list[dict[str, Any]] | None = None,
        deny_pr_token: bool = False,
        draft_unsupported: bool = False,
        transient_pr_failures: int = 0,
    ) -> None:
        self.compare_status = compare_status
        self.behind_by = behind_by
        self.compare_files = compare_files or []
        self.base_commit_missing = base_commit_missing
        self.inst_suspended = inst_suspended
        self.ref_exists_sha = ref_exists_sha
        self.ref_commit_parents = (
            ref_commit_parents if ref_commit_parents is not None else [_BASE_SHA]
        )
        self.ref_commit_tree = ref_commit_tree or _NEW_TREE_SHA
        self.existing_prs = list(existing_prs or [])
        self.deny_pr_token = deny_pr_token
        self.draft_unsupported = draft_unsupported
        self.transient_pr_failures = transient_pr_failures
        self.blob_calls = 0
        self.tree_calls = 0
        self.commit_calls = 0
        self.ref_post_calls = 0
        self.pr_post_calls = 0
        self.pr_post_bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if path == "/app/installations/77" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": 77,
                    "account": {"login": "acme", "type": "Organization"},
                    "permissions": {"contents": "write", "pull_requests": "write"},
                    "suspended_at": "2026-12-20T00:00:00Z" if self.inst_suspended else None,
                },
            )

        if path == "/app/installations/77/access_tokens" and method == "POST":
            perms = body.get("permissions", {})
            if perms == {"pull_requests": "write"} and self.deny_pr_token:
                return httpx.Response(
                    422,
                    json={"message": "Requested pull_requests:write permission not granted"},
                )
            exp = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            return httpx.Response(
                201, json={"token": "ghs_mock_token", "expires_at": exp, "permissions": perms}
            )

        if path == f"/repos/acme/widget/git/commits/{_BASE_SHA}" and method == "GET":
            if self.base_commit_missing:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "sha": _BASE_SHA,
                    "tree": {"sha": _BASE_TREE_SHA},
                    "parents": [{"sha": "0" * 40}],
                    "message": "base",
                },
            )

        if path.startswith("/repos/acme/widget/git/commits/") and method == "GET":
            sha = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "tree": {"sha": self.ref_commit_tree},
                    "parents": [{"sha": p} for p in self.ref_commit_parents],
                    "message": "existing",
                },
            )

        if path.startswith("/repos/acme/widget/compare/") and method == "GET":
            if self.base_commit_missing:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "status": self.compare_status,
                    "ahead_by": 1 if self.compare_status in {"ahead", "diverged"} else 0,
                    "behind_by": self.behind_by,
                    "total_commits": self.behind_by,
                    "files": [{"filename": f} for f in self.compare_files],
                },
            )

        if path == "/repos/acme/widget/git/blobs" and method == "POST":
            self.blob_calls += 1
            return httpx.Response(201, json={"sha": _BLOB_SHA})

        if path == "/repos/acme/widget/git/trees" and method == "POST":
            self.tree_calls += 1
            return httpx.Response(201, json={"sha": _NEW_TREE_SHA})

        if path == "/repos/acme/widget/git/commits" and method == "POST":
            self.commit_calls += 1
            return httpx.Response(
                201,
                json={
                    "sha": _NEW_COMMIT_SHA,
                    "tree": {"sha": _NEW_TREE_SHA},
                    "parents": [{"sha": _BASE_SHA}],
                    "message": body.get("message", ""),
                },
            )

        if path.startswith("/repos/acme/widget/git/ref/heads/") and method == "GET":
            if self.ref_exists_sha is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "ref": f"refs/heads/{path.split('/git/ref/heads/', 1)[1]}",
                    "object": {"sha": self.ref_exists_sha, "type": "commit"},
                },
            )

        if path == "/repos/acme/widget/git/refs" and method == "POST":
            self.ref_post_calls += 1
            if self.ref_exists_sha is not None:
                return httpx.Response(422, json={"message": "Reference already exists"})
            return httpx.Response(
                201,
                json={
                    "ref": body["ref"],
                    "object": {"sha": body["sha"], "type": "commit"},
                },
            )

        if path == "/repos/acme/widget/pulls" and method == "GET":
            return httpx.Response(200, json=self.existing_prs)

        if path == "/repos/acme/widget/pulls" and method == "POST":
            self.pr_post_calls += 1
            self.pr_post_bodies.append(body)
            if self.transient_pr_failures > 0:
                self.transient_pr_failures -= 1
                return httpx.Response(503, json={"message": "Service Unavailable"})
            if self.draft_unsupported:
                return httpx.Response(
                    422,
                    json={"message": "Draft pull requests are not supported on this plan"},
                )
            return httpx.Response(
                201,
                json={
                    "id": 901,
                    "node_id": "PR_node_901",
                    "number": 101,
                    "state": "open",
                    "draft": True,
                    "merged": False,
                    "title": body["title"],
                    "html_url": "https://github.com/acme/widget/pull/101",
                    "head": {"ref": body["head"], "sha": _NEW_COMMIT_SHA},
                    "base": {"ref": body["base"], "sha": _BASE_SHA},
                },
            )

        raise AssertionError(f"Unexpected GitHub call: {method} {path}")


class _MockExportSandboxClient:
    def __init__(self, *, diff_hash: str, files: dict[str, bytes]) -> None:
        self.diff_hash = diff_hash
        self.files = files
        self.destroyed_runs: list[str] = []
        self.ensure_calls = 0

    async def get_sandbox(self, run_id: str) -> Any:
        from tools.sandbox_client import SandboxMetadata

        self.ensure_calls += 1
        return SandboxMetadata(
            run_id=run_id,
            task_id="t1",
            branch_name="agent/t1-r1",
            base_sha=_BASE_SHA,
            status="running",
            created_at=datetime.now(UTC),
        )

    async def export_changed_files(self, run_id: str, *, allowed_paths: list[str]) -> Any:
        from tools.sandbox_client import ExportChangedFilesResult, ExportedFile

        _ = (run_id, allowed_paths)
        exported = []
        total = 0
        for path, raw in self.files.items():
            total += len(raw)
            exported.append(
                ExportedFile(
                    path=path,
                    sha256=hashlib.sha256(raw).hexdigest(),
                    size=len(raw),
                    content_base64=base64.b64encode(raw).decode("ascii"),
                )
            )
        return ExportChangedFilesResult(
            base_sha=_BASE_SHA,
            branch_name="agent/t1-r1",
            diff_hash=self.diff_hash,
            total_bytes=total,
            files=exported,
        )

    async def destroy_sandbox(self, run_id: str) -> bool:
        self.destroyed_runs.append(run_id)
        return True

    async def aclose(self) -> None:
        return None


def _make_ctx(
    db: _PublishFakeDB,
    settings: WorkerSettings,
    *,
    sandbox_client: Any = None,
    github_client: GitHubClient | None = None,
) -> WorkerExecutionContext:
    async def _no_cancel(_stage: str) -> None:
        return None

    async def _no_checkout() -> Any:
        raise AssertionError("checkout not expected in publish unit test")

    async def _fast_sleep(_d: float) -> None:
        return None

    return WorkerExecutionContext(
        settings=settings,
        task_id=db.task.id,
        run_id=db.run.id,
        repository=db.repository,
        installation=db.installation,
        session_factory=db.session_factory(),
        redis_client=_InMemoryRedis(),  # type: ignore[arg-type]
        audit=AuditRecorder(db.session_factory()),
        router=LLMRouter(
            settings,
            primary_provider=None,  # type: ignore[arg-type]
            daily_quota_store=InMemoryDailyQuotaStore(),
        ),
        check_cancelled=_no_cancel,
        ensure_checkout=_no_checkout,
        sandbox_client=sandbox_client,
        github_write_client=github_client,
        publish_sleep_fn=_fast_sleep,
    )


def _gh_client(settings: WorkerSettings, server: _MockGitHubServer) -> GitHubClient:
    async def _fast_sleep(_d: float) -> None:
        return None

    assert settings.GITHUB_APP_ID is not None
    assert settings.GITHUB_APP_PRIVATE_KEY_PATH is not None
    return GitHubClient(
        GitHubClientConfig(
            app_id=settings.GITHUB_APP_ID,
            private_key_path=settings.GITHUB_APP_PRIVATE_KEY_PATH,
            write_enabled=settings.GITHUB_WRITE_ENABLED,
            backoff_base_seconds=0.0,
        ),
        transport=httpx.MockTransport(server.handler),
        sleep=_fast_sleep,
    )


@pytest.mark.asyncio
async def test_publish_happy_path_and_sandbox_cleanup(tmp_path: Path) -> None:
    db, files = _seed_ready_for_review_db()
    settings = _worker_settings(tmp_path)
    diff_hash = str(list(db.artifacts.values())[2].artifact_metadata["content_hash"])
    sb = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    server = _MockGitHubServer(compare_status="behind", behind_by=2, compare_files=["app/calc.py"])
    gh = _gh_client(settings, server)
    ctx = _make_ctx(db, settings, sandbox_client=sb, github_client=gh)

    final_state = await run_publish_sequence(
        ctx, {"current_stage": "creating_pr"}, github_client=gh
    )
    await gh.aclose()

    assert final_state["current_stage"] == "pr_created"
    assert db.task.status == TaskStatus.COMPLETED
    assert db.task.current_stage == "pr_created"
    assert db.run.status == TaskStatus.COMPLETED
    assert len(sb.destroyed_runs) == 1

    pr_row = next(iter(db.pull_requests.values()))
    assert pr_row.publish_state == "PR_CREATED"
    assert pr_row.commit_sha == _NEW_COMMIT_SHA
    assert pr_row.tree_sha == _NEW_TREE_SHA
    assert pr_row.pr_number == 101
    assert pr_row.pr_node_id == "PR_node_901"
    assert pr_row.pr_state == "draft"
    assert server.pr_post_bodies[0]["draft"] is True
    assert "app/calc.py" in server.pr_post_bodies[0]["body"]
    assert "advanced by 2 commit(s)" in server.pr_post_bodies[0]["body"]


@pytest.mark.asyncio
async def test_pre_publish_failures_and_guard_failures(tmp_path: Path) -> None:
    # 1. No approval -> FinalReviewApprovalGuardError
    db_no_appr, files = _seed_ready_for_review_db(approved=False)
    async with db_no_appr.session_factory()() as session:
        with pytest.raises(FinalReviewApprovalGuardError):
            await require_approved_final_review(session, db_no_appr.task.id)

    # 2. Expired approval -> FinalReviewApprovalGuardError
    db_exp, _ = _seed_ready_for_review_db(approved=True, expired=True)
    async with db_exp.session_factory()() as session:
        with pytest.raises(FinalReviewApprovalGuardError, match="expired"):
            await require_approved_final_review(session, db_exp.task.id)

    # 3. Stale hash -> FinalReviewApprovalGuardError
    db_stale, _ = _seed_ready_for_review_db()
    next(iter(db_stale.approvals.values())).diff_hash = "f" * 64
    async with db_stale.session_factory()() as session:
        with pytest.raises(FinalReviewApprovalGuardError, match="diff_hash"):
            await require_approved_final_review(session, db_stale.task.id)

    # 4. needs_human_review outcome -> FinalReviewApprovalGuardError
    db_nhr, _ = _seed_ready_for_review_db(outcome="needs_human_review", approved=True)
    async with db_nhr.session_factory()() as session:
        with pytest.raises(FinalReviewApprovalGuardError, match="ready_for_review"):
            await require_approved_final_review(session, db_nhr.task.id)

    # 5. Suspended installation -> GITHUB_PERMISSION_NOT_GRANTED
    db_susp, files = _seed_ready_for_review_db(suspended=True)
    settings = _worker_settings(tmp_path)
    server = _MockGitHubServer()
    gh = _gh_client(settings, server)
    res = await run_publish_sequence(_make_ctx(db_susp, settings), {}, github_client=gh)
    assert res["current_stage"] == "pr_retry_available"
    assert res["failure_reason"] == "GITHUB_PERMISSION_NOT_GRANTED"

    # 6. Base commit diverged / unavailable -> BASE_COMMIT_UNAVAILABLE
    db_div, _ = _seed_ready_for_review_db()
    server_div = _MockGitHubServer(compare_status="diverged")
    gh_div = _gh_client(settings, server_div)
    res_div = await run_publish_sequence(_make_ctx(db_div, settings), {}, github_client=gh_div)
    assert res_div["failure_reason"] == "BASE_COMMIT_UNAVAILABLE"

    # 7. Kill switch off -> GITHUB_WRITE_DISABLED
    db_ks, _ = _seed_ready_for_review_db()
    settings_off = _worker_settings(tmp_path, write_enabled=False)
    gh_off = _gh_client(settings_off, _MockGitHubServer())
    res_ks = await run_publish_sequence(_make_ctx(db_ks, settings_off), {}, github_client=gh_off)
    assert res_ks["failure_reason"] == "GITHUB_WRITE_DISABLED"
    assert db_ks.task.status == TaskStatus.CREATING_PR


@pytest.mark.asyncio
async def test_branch_exists_adopt_and_conflict(tmp_path: Path) -> None:
    settings = _worker_settings(tmp_path)

    # Adopt when branch points at our commit SHA
    db1, files = _seed_ready_for_review_db()
    diff_hash = str(list(db1.artifacts.values())[2].artifact_metadata["content_hash"])
    sb1 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s1 = _MockGitHubServer(ref_exists_sha=_NEW_COMMIT_SHA)
    gh1 = _gh_client(settings, s1)
    res1 = await run_publish_sequence(
        _make_ctx(db1, settings, sandbox_client=sb1), {}, github_client=gh1
    )
    assert res1["current_stage"] == "pr_created"
    assert db1.task.status == TaskStatus.COMPLETED

    # Adopt when branch commit has matching (parent, tree)
    db2, files = _seed_ready_for_review_db()
    sb2 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s2 = _MockGitHubServer(
        ref_exists_sha="6" * 40,
        ref_commit_parents=[_BASE_SHA],
        ref_commit_tree=_NEW_TREE_SHA,
    )
    gh2 = _gh_client(settings, s2)
    res2 = await run_publish_sequence(
        _make_ctx(db2, settings, sandbox_client=sb2), {}, github_client=gh2
    )
    assert res2["current_stage"] == "pr_created"
    assert next(iter(db2.pull_requests.values())).commit_sha == "6" * 40

    # Conflict when branch points to unrelated commit
    db3, files = _seed_ready_for_review_db()
    sb3 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s3 = _MockGitHubServer(
        ref_exists_sha="7" * 40,
        ref_commit_parents=["9" * 40],
        ref_commit_tree="8" * 40,
    )
    gh3 = _gh_client(settings, s3)
    res3 = await run_publish_sequence(
        _make_ctx(db3, settings, sandbox_client=sb3), {}, github_client=gh3
    )
    assert res3["current_stage"] == "pr_retry_available"
    assert res3["failure_reason"] == "BRANCH_CONFLICT"
    assert next(iter(db3.pull_requests.values())).head_modified_externally is True


@pytest.mark.asyncio
async def test_pr_exists_open_adopts_closed_fails_and_draft_unsupported(tmp_path: Path) -> None:
    settings = _worker_settings(tmp_path)

    # Open PR adopted
    db1, files = _seed_ready_for_review_db()
    diff_hash = str(list(db1.artifacts.values())[2].artifact_metadata["content_hash"])
    sb1 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s1 = _MockGitHubServer(
        existing_prs=[
            {
                "id": 88,
                "node_id": "PR_open_88",
                "number": 88,
                "state": "open",
                "draft": True,
                "merged": False,
                "title": "Fix #42",
                "html_url": "https://github.com/acme/widget/pull/88",
                "head": {"ref": "agent/t1-r1", "sha": _NEW_COMMIT_SHA},
                "base": {"ref": "main", "sha": _BASE_SHA},
            }
        ]
    )
    res1 = await run_publish_sequence(
        _make_ctx(db1, settings, sandbox_client=sb1), {}, github_client=_gh_client(settings, s1)
    )
    assert res1["current_stage"] == "pr_created"
    assert s1.pr_post_calls == 0
    assert next(iter(db1.pull_requests.values())).pr_number == 88

    # Closed PR fails with PR_EXISTS_CLOSED and never reopens
    db2, files = _seed_ready_for_review_db()
    sb2 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s2 = _MockGitHubServer(
        existing_prs=[
            {
                "id": 89,
                "node_id": "PR_closed_89",
                "number": 89,
                "state": "closed",
                "draft": True,
                "merged": False,
                "title": "Fix #42",
                "html_url": "https://github.com/acme/widget/pull/89",
                "head": {"ref": "agent/t1-r1", "sha": _NEW_COMMIT_SHA},
                "base": {"ref": "main", "sha": _BASE_SHA},
            }
        ]
    )
    res2 = await run_publish_sequence(
        _make_ctx(db2, settings, sandbox_client=sb2), {}, github_client=_gh_client(settings, s2)
    )
    assert res2["current_stage"] == "pr_retry_available"
    assert res2["failure_reason"] == "PR_EXISTS_CLOSED"
    assert s2.pr_post_calls == 0

    # Draft unsupported never creates a non-draft PR
    db3, files = _seed_ready_for_review_db()
    sb3 = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s3 = _MockGitHubServer(draft_unsupported=True)
    res3 = await run_publish_sequence(
        _make_ctx(db3, settings, sandbox_client=sb3), {}, github_client=_gh_client(settings, s3)
    )
    assert res3["current_stage"] == "pr_retry_available"
    assert res3["failure_reason"] == "DRAFT_PR_UNSUPPORTED"
    assert s3.pr_post_calls == 1
    assert s3.pr_post_bodies[0]["draft"] is True


@pytest.mark.asyncio
async def test_crash_recovery_permission_retry_and_concurrent_publish(tmp_path: Path) -> None:
    settings = _worker_settings(tmp_path, auto_retry_attempts=0)
    db, files = _seed_ready_for_review_db()
    diff_hash = str(list(db.artifacts.values())[2].artifact_metadata["content_hash"])
    sb = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    server = _MockGitHubServer()
    gh = _gh_client(settings, server)

    # Crash right before create_branch (after COMMIT_CREATED)
    async def crash_at_branch(step: str) -> None:
        if step == "create_branch":
            raise RuntimeError("Simulated worker crash after commit")

    with pytest.raises(RuntimeError, match="crash after commit"):
        await run_publish_sequence(
            _make_ctx(db, settings, sandbox_client=sb),
            {},
            github_client=gh,
            on_before_node=crash_at_branch,
        )
    assert next(iter(db.pull_requests.values())).publish_state == "COMMIT_CREATED"
    assert server.commit_calls == 1

    # Resume and fail at PR step due to missing pull_requests:write permission
    server.deny_pr_token = True
    res_perm = await run_publish_sequence(
        _make_ctx(db, settings, sandbox_client=sb), {}, github_client=gh
    )
    assert res_perm["current_stage"] == "pr_retry_available"
    assert res_perm["failure_reason"] == "GITHUB_PERMISSION_NOT_GRANTED"
    assert next(iter(db.pull_requests.values())).publish_state == "BRANCH_CREATED"
    assert server.commit_calls == 1  # No duplicate commit
    assert server.ref_post_calls == 1

    # Grant permission and retry: succeeds without creating a second commit or branch
    server.deny_pr_token = False
    res_ok = await run_publish_sequence(
        _make_ctx(db, settings, sandbox_client=sb), {}, github_client=gh
    )
    assert res_ok["current_stage"] == "pr_created"
    assert server.commit_calls == 1
    assert server.ref_post_calls == 1
    assert server.pr_post_calls == 1

    # Concurrent publish attempts on a fresh DB produce only one commit/branch/PR
    db_conc, files = _seed_ready_for_review_db()
    sb_conc = _MockExportSandboxClient(diff_hash=diff_hash, files=files)
    s_conc = _MockGitHubServer()
    gh_conc = _gh_client(settings, s_conc)
    r_a, r_b = await asyncio.gather(
        run_publish_sequence(
            _make_ctx(db_conc, settings, sandbox_client=sb_conc), {}, github_client=gh_conc
        ),
        run_publish_sequence(
            _make_ctx(db_conc, settings, sandbox_client=sb_conc), {}, github_client=gh_conc
        ),
    )
    assert r_a["current_stage"] == "pr_created"
    assert r_b["current_stage"] == "pr_created"
    assert len(db_conc.pull_requests) == 1
    assert s_conc.pr_post_calls <= 1


@pytest.mark.asyncio
async def test_final_review_interrupt_reject_and_sweeper_expiry(tmp_path: Path) -> None:
    from tests.test_coding_graph import (
        _approve_latest_plan,
        _build_sandbox_client,
        _run_up_to_approval,
        _valid_edits_batch,
    )

    task, run, coding_db, redis, saver, router, _prov, settings = await _run_up_to_approval(
        tmp_path,
        llm_payloads=[_valid_edits_batch(), _review_payload()],
    )
    plan_appr = _approve_latest_plan(task, coding_db)
    server = _TestingMockSandboxServer(run_tests_handler=lambda _b: _ok_test_payload(passed=3))
    sc = _build_sandbox_client(coding_db, run, server)

    stage = await run_resume_async(
        str(run.id),
        str(plan_appr.id),
        settings=settings,
        session_factory=coding_db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sc,
    )
    assert stage == "ready_for_review"
    final_apprs = [a for a in coding_db.approvals.values() if a.approval_type == "final_review"]
    assert len(final_apprs) == 1
    final_appr = final_apprs[0]

    # Reject final review -> CANCELLED with FINAL_REVIEW_REJECTED
    final_appr.decision = "rejected"
    final_appr.status = "rejected"
    final_appr.decided_at = datetime.now(UTC)
    rej_stage = await run_resume_async(
        str(run.id),
        str(final_appr.id),
        settings=settings,
        session_factory=coding_db.session_factory(),
        redis_client=redis,  # type: ignore[arg-type]
        github_client=_DummyGH(),
        checkout_fn=_make_fake_checkout(tmp_path),
        cleanup_fn=lambda *_a, **_kw: None,
        router=router,
        checkpointer=saver,
        sandbox_client=sc,
    )
    await sc.aclose()
    assert rej_stage == "await_final_review"
    assert task.status == TaskStatus.CANCELLED
    assert task.failure_reason == "FINAL_REVIEW_REJECTED"

    # Sweeper expires overdue pending final_review approval -> CANCELLED / FINAL_REVIEW_EXPIRED
    db_exp, _ = _seed_ready_for_review_db(approved=False, expired=True)
    sweep_res = await sweep_approvals_async(
        settings=_worker_settings(tmp_path),
        session_factory=db_exp.session_factory(),
        enqueue_resume_fn=lambda *_args: None,
    )
    assert sweep_res["expired"] == 1
    assert db_exp.task.status == TaskStatus.CANCELLED
    assert db_exp.task.failure_reason == "FINAL_REVIEW_EXPIRED"


def test_structural_no_github_write_reachable_without_final_review_guard(tmp_path: Path) -> None:
    """Verify graph topology & AST: no GitHub write path is reachable without guard."""
    db, _ = _seed_ready_for_review_db()
    settings = _worker_settings(tmp_path)
    ctx = _make_ctx(db, settings)
    compiled = build_investigation_graph(ctx, checkpointer=MemorySaver(), include_publish=True)
    graph_repr = compiled.get_graph()

    # Check reachability from __start__ to publish_pr must pass through await_final_review.
    edges = [(e.source, e.target) for e in graph_repr.edges]
    assert ("finalize_verification", "await_final_review") in edges
    assert ("await_final_review", "publish_pr") in edges
    incoming_to_publish = [src for src, dst in edges if dst == "publish_pr"]
    assert incoming_to_publish == ["await_final_review"]

    # Check AST of graphs/publish.py: every node calling a GitHub write method calls
    # require_approved_final_review before any github_client.* call.
    src_text = inspect.getsource(publish_mod)
    tree = ast.parse(src_text)
    write_methods = {
        "get_contents_write_token",
        "get_pull_requests_write_token",
        "create_blob",
        "create_tree",
        "create_commit",
        "create_ref",
        "create_draft_pull_request",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name.endswith("_node"):
            called_names = [
                n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                for n in ast.walk(node)
                if isinstance(n, ast.Call)
            ]
            if any(m in write_methods for m in called_names):
                assert "require_approved_final_review" in called_names, (
                    f"{node.name} calls GitHub write method without require_approved_final_review"
                )
                guard_idx = called_names.index("require_approved_final_review")
                first_write_idx = min(
                    idx for idx, name in enumerate(called_names) if name in write_methods
                )
                assert guard_idx < first_write_idx, (
                    f"{node.name} must call require_approved_final_review BEFORE GitHub writes"
                )


@pytest.mark.asyncio
async def test_load_test_run_claims_skips_aggregate_test_run_artifacts() -> None:
    db, _ = _seed_ready_for_review_db()
    run_uuid = db.run.id
    ver_art = next(a for a in db.artifacts.values() if a.artifact_type == "verification_result")
    agg_id = uuid.uuid4()
    db.artifacts[agg_id] = Artifact(
        id=agg_id,
        run_id=run_uuid,
        artifact_type="test_run",
        artifact_metadata={"relevant": {"exit_code": 0}, "broad": None, "failure_labels": []},
        created_at=datetime.now(UTC),
    )
    ver_result = VerificationResult.model_validate(ver_art.artifact_metadata)
    async with db.session_factory()() as session:
        claims = await publish_mod._load_test_run_claims(
            session,
            run_id=run_uuid,
            verification=ver_result,
        )
    assert len(claims) >= 1
