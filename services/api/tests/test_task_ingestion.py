from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from github_client import (
    GitHubIssue as RemoteIssue,
)
from github_client import (
    GitHubIssueComment as RemoteComment,
)
from github_client import (
    GitHubLabel as RemoteLabel,
)
from github_client import (
    GitHubRepository as RemoteRepository,
)
from github_client import (
    IssueIsPullRequest,
    NotFound,
    PermissionDenied,
    RateLimited,
    Upstream,
)
from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import get_current_user, get_optional_github_client, get_task_enqueuer
from app.api.v1.tasks import _map_task_github_error
from app.core.config import ConfigurationError, Settings, load_settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    AgentEvent,
    Artifact,
    GitHubInstallation,
    Repository,
    Task,
    TaskRun,
    TaskStatus,
    User,
)
from app.services.issue_snapshot import build_issue_snapshot
from app.services.task_queue import derive_celery_task_id


class MockTaskGitHubClient:
    """Mocked GitHub client tracking calls for task creation tests."""

    def __init__(
        self,
        *,
        repos: dict[tuple[str, str], RemoteRepository] | None = None,
        issues: dict[tuple[str, str, int], RemoteIssue] | None = None,
        comments: dict[tuple[str, str, int], list[RemoteComment]] | None = None,
        repo_error: Exception | None = None,
        issue_error: Exception | None = None,
    ) -> None:
        self.repos = repos or {}
        self.issues = issues or {}
        self.comments = comments or {}
        self.repo_error = repo_error
        self.issue_error = issue_error
        self.calls: list[str] = []

    async def get_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
    ) -> RemoteRepository:
        self.calls.append(f"get_repository:{installation_id}:{owner}/{repo}")
        if self.repo_error is not None:
            raise self.repo_error
        key = (owner, repo)
        if key not in self.repos:
            raise NotFound("Repo not found", status_code=404)
        return self.repos[key]

    async def get_issue(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> RemoteIssue:
        self.calls.append(f"get_issue:{installation_id}:{owner}/{repo}#{issue_number}")
        if self.issue_error is not None:
            raise self.issue_error
        key = (owner, repo, issue_number)
        if key not in self.issues:
            raise NotFound("Issue not found", status_code=404)
        return self.issues[key]

    async def list_issue_comments(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        issue_number: int,
        *,
        max_comments: int = 50,
    ) -> list[RemoteComment]:
        self.calls.append(f"list_issue_comments:{installation_id}:{owner}/{repo}#{issue_number}")
        return self.comments.get((owner, repo, issue_number), [])[:max_comments]


class _FakeExecuteResult:
    def __init__(
        self,
        *,
        scalar_one: Any = None,
        first_row: tuple[Any, ...] | None = None,
    ) -> None:
        self._scalar_one = scalar_one
        self._first_row = first_row

    def scalar_one_or_none(self) -> Any:
        return self._scalar_one

    def scalar_one(self) -> Any:
        return self._scalar_one

    def first(self) -> tuple[Any, ...] | None:
        return self._first_row


class FakeTaskSession:
    """In-memory AsyncSession stub for testing POST /api/v1/tasks without Postgres."""

    def __init__(
        self,
        *,
        repo_row: tuple[Repository, GitHubInstallation] | None,
        existing_task: Task | None = None,
    ) -> None:
        self.repo_row = repo_row
        self.existing_task = existing_task
        self.added: list[Any] = []
        self.committed = False

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
        self.added.append(obj)
        if isinstance(obj, Task):
            self.existing_task = obj

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, stmt: Any) -> _FakeExecuteResult:
        sql = str(stmt)
        if "FROM tasks" in sql:
            return _FakeExecuteResult(scalar_one=self.existing_task)
        if "FROM repositories" in sql:
            return _FakeExecuteResult(first_row=self.repo_row)
        return _FakeExecuteResult()


def _make_settings(
    tmp_path: Path,
    *,
    dev_email: str = "dev-user@example.com",
    db_url: str = "postgresql+asyncpg://user:pass@localhost:5432/app",
    supported_languages: list[str] | None = None,
    max_comments: int = 2,
    max_body_chars: int = 25,
) -> Settings:
    pem_path = tmp_path / "github-app.pem"
    pem_path.write_text("placeholder-test-pem", encoding="utf-8")
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(db_url),
        REDIS_URL=RedisDsn("redis://localhost:6379/1"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL=dev_email,
        GITHUB_INTEGRATION_ENABLED=True,
        GITHUB_APP_ID=99999,
        GITHUB_APP_SLUG="teammate-test-app",
        GITHUB_APP_PRIVATE_KEY_PATH=pem_path,
        GITHUB_WEBHOOK_SECRET=SecretStr("whsec-test-secret-value"),
        STATE_SIGNING_SECRET=SecretStr("state-signing-secret-at-least-32-bytes"),
        WEB_BASE_URL=AnyHttpUrl("http://localhost:3000"),
        ISSUE_MAX_COMMENTS=max_comments,
        ISSUE_MAX_BODY_CHARS=max_body_chars,
        SUPPORTED_LANGUAGES=supported_languages or ["python"],
    )


def _remote_repo(
    *,
    repo_id: int = 500,
    owner: str = "acme",
    name: str = "widget",
    language: str | None = "Python",
) -> RemoteRepository:
    return RemoteRepository(
        id=repo_id,
        owner=owner,
        name=name,
        full_name=f"{owner}/{name}",
        private=False,
        default_branch="main",
        language=language,
        size_kb=256,
        archived=False,
        disabled=False,
    )


def _remote_issue(
    number: int = 42,
    *,
    title: str = "Fix null validation",
    body: str | None = "Detailed issue body",
    state: Literal["open", "closed"] = "open",
    comments_count: int = 1,
) -> RemoteIssue:
    return RemoteIssue(
        id=2000 + number,
        number=number,
        title=title,
        body=body,
        state=state,
        labels=[RemoteLabel(name="bug", color="d73a4a")],
        author_login="octocat",
        comments_count=comments_count,
        html_url=AnyHttpUrl(f"https://github.com/acme/widget/issues/{number}"),
        created_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
    )


def _remote_comment(comment_id: int, body: str) -> RemoteComment:
    return RemoteComment(
        id=comment_id,
        body=body,
        author_login="alice",
        created_at=datetime(2026, 12, 2, 10, comment_id, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 10, comment_id, tzinfo=UTC),
    )


# ---------------------------------------------------------------------------
# Pure unit tests (no external DB or Redis required)
# ---------------------------------------------------------------------------


def test_supported_languages_setting_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    base_env = {
        "ENVIRONMENT": "test",
        "LOG_LEVEL": "INFO",
        "DATABASE_URL": "postgresql+asyncpg://app:secret@localhost:5432/db",
        "REDIS_URL": "redis://localhost:6379/0",
        "CORS_ORIGINS": "http://localhost:3000",
        "DEV_USER_EMAIL": "dev@example.com",
    }
    for key, value in base_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SUPPORTED_LANGUAGES", raising=False)
    assert load_settings().SUPPORTED_LANGUAGES == ["python"]

    monkeypatch.setenv("SUPPORTED_LANGUAGES", "Python, TypeScript , python")
    assert load_settings().SUPPORTED_LANGUAGES == ["python", "typescript"]

    monkeypatch.setenv("SUPPORTED_LANGUAGES", '["Python"]')
    assert load_settings().SUPPORTED_LANGUAGES == ["python"]

    monkeypatch.setenv("SUPPORTED_LANGUAGES", "   ")
    with pytest.raises(ConfigurationError):
        load_settings()


def test_build_issue_snapshot_caps_size_hashes_and_marks_untrusted() -> None:
    issue = _remote_issue(42, body="A" * 500, comments_count=5)
    comments = [_remote_comment(idx, f"Comment-{idx}-" + ("B" * 300)) for idx in range(1, 6)]

    snapshot = build_issue_snapshot(
        issue,
        comments,
        max_comments=3,
        max_body_chars=100,
        max_snapshot_bytes=700,
    )

    assert snapshot["untrusted"] is True
    assert snapshot["untrusted_source"] == "github_issue"
    assert snapshot["fetched_at"]
    assert str(snapshot["content_hash"]).startswith("sha256:")
    assert snapshot["snapshot_truncated"] is True
    assert len(json.dumps(snapshot, separators=(",", ":")).encode("utf-8")) <= 700


def test_map_task_github_error_codes() -> None:
    with pytest.raises(HTTPException) as pr_exc:
        _map_task_github_error(IssueIsPullRequest("pr", status_code=404), context="issue")
    assert pr_exc.value.status_code == 422
    assert pr_exc.value.detail == {  # type: ignore[comparison-overlap]
        "code": "issue_is_pull_request",
        "message": "The specified GitHub number refers to a pull request, not an issue",
    }

    with pytest.raises(HTTPException) as nf_exc:
        _map_task_github_error(NotFound("missing", status_code=404), context="issue")
    assert nf_exc.value.status_code == 404
    assert isinstance(nf_exc.value.detail, dict)
    assert nf_exc.value.detail["code"] == "issue_not_found"

    with pytest.raises(HTTPException) as perm_exc:
        _map_task_github_error(PermissionDenied("forbidden", status_code=403), context="repository")
    assert perm_exc.value.status_code == 403
    assert isinstance(perm_exc.value.detail, dict)
    assert perm_exc.value.detail["code"] == "repository_not_connected"

    with pytest.raises(HTTPException) as rl_exc:
        _map_task_github_error(
            RateLimited("rate", status_code=429, retry_after_seconds=25.0),
            context="issue",
        )
    assert rl_exc.value.status_code == 429
    assert rl_exc.value.headers == {"Retry-After": "25"}

    with pytest.raises(HTTPException) as up_exc:
        _map_task_github_error(Upstream("down", status_code=503), context="issue")
    assert up_exc.value.status_code == 502


class _FakeIngestionEnqueuer:
    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def enqueue_investigation(self, task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        self.calls.append((task_id, run_id))
        return derive_celery_task_id(run_id)

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        return f"resume:{approval_id}:{run_id}"

    def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_create_task_rejections_replay_and_success_unit(tmp_path: Path) -> None:
    user = User(id=uuid.uuid4(), email="dev-user@example.com")
    installation = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=77,
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    repo = Repository(
        id=uuid.uuid4(),
        installation_id=installation.id,
        github_repo_id=500,
        owner="acme",
        name="widget",
        is_active=True,
    )
    mock_gh = MockTaskGitHubClient(
        repos={("acme", "widget"): _remote_repo(language="Python")},
        issues={
            ("acme", "widget", 42): _remote_issue(
                42,
                body="0123456789012345678901234EXTRA",
                comments_count=3,
            ),
            ("acme", "widget", 43): _remote_issue(43, state="closed"),
        },
        comments={
            ("acme", "widget", 42): [
                _remote_comment(1, "First short comment"),
                _remote_comment(2, "0123456789012345678901234OVERFLOW"),
                _remote_comment(3, "Third comment trimmed by ISSUE_MAX_COMMENTS"),
            ]
        },
    )

    fake_session = FakeTaskSession(repo_row=(repo, installation))
    fake_enqueuer = _FakeIngestionEnqueuer()
    app = create_app(settings=_make_settings(tmp_path, max_comments=2, max_body_chars=25))
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = lambda: fake_session
    app.dependency_overrides[get_optional_github_client] = lambda: mock_gh
    app.dependency_overrides[get_task_enqueuer] = lambda: fake_enqueuer
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Success creates Task, TaskRun, issue_snapshot Artifact, and 2 events.
            ok_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-success"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert ok_res.status_code == 201
            ok_body = ok_res.json()
            assert ok_body["issue_title"] == "Fix null validation"
            assert ok_body["issue_url"] == "https://github.com/acme/widget/issues/42"
            assert fake_session.committed is True

            artifacts = [obj for obj in fake_session.added if isinstance(obj, Artifact)]
            events = [obj for obj in fake_session.added if isinstance(obj, AgentEvent)]
            assert len(artifacts) == 1
            assert artifacts[0].artifact_type == "issue_snapshot"
            assert artifacts[0].artifact_metadata["untrusted"] is True
            assert artifacts[0].artifact_metadata["body"] == "0123456789012345678901234"
            assert len(artifacts[0].artifact_metadata["comments"]) == 2
            assert [e.event_type for e in events] == [
                "task_created",
                "issue_ingested",
                "task_queued",
            ]
            assert ok_body["status"] == TaskStatus.QUEUED.value

            # 2. Replay returns existing task WITHOUT calling GitHub again.
            calls_before_replay = len(mock_gh.calls)
            replay_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-success"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert replay_res.status_code == 200
            assert replay_res.json()["id"] == ok_body["id"]
            assert len(mock_gh.calls) == calls_before_replay

            # 3. Missing language allowed with warning event.
            fake_session.existing_task = None
            fake_session.added.clear()
            mock_gh.repos[("acme", "widget")] = _remote_repo(language=None)
            no_lang_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-no-lang"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert no_lang_res.status_code == 201
            no_lang_events = [
                obj.event_type for obj in fake_session.added if isinstance(obj, AgentEvent)
            ]
            assert no_lang_events == [
                "task_created",
                "issue_ingested",
                "repository_language_unknown",
                "task_queued",
            ]

            # 4. Unsupported primary language -> 422 repository_unsupported.
            fake_session.existing_task = None
            mock_gh.repos[("acme", "widget")] = _remote_repo(language="JavaScript")
            unsup_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-js"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert unsup_res.status_code == 422
            assert unsup_res.json()["detail"]["code"] == "repository_unsupported"

            # 5. Issue closed -> 422 issue_closed.
            mock_gh.repos[("acme", "widget")] = _remote_repo(language="Python")
            closed_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-closed"},
                json={"repository_id": str(repo.id), "issue_number": 43},
            )
            assert closed_res.status_code == 422
            assert closed_res.json()["detail"]["code"] == "issue_closed"

            # 6. Issue not found -> 404 issue_not_found.
            not_found_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-404"},
                json={"repository_id": str(repo.id), "issue_number": 999},
            )
            assert not_found_res.status_code == 404
            assert not_found_res.json()["detail"]["code"] == "issue_not_found"

            # 7. Issue is pull request -> 422 issue_is_pull_request.
            mock_gh.issue_error = IssueIsPullRequest("is pr", status_code=404)
            pr_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-pr"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert pr_res.status_code == 422
            assert pr_res.json()["detail"]["code"] == "issue_is_pull_request"

            # 8. Inactive repo / deleted installation -> 403 repository_not_connected.
            mock_gh.issue_error = None
            repo.is_active = False
            inactive_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-inactive"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert inactive_res.status_code == 403
            assert inactive_res.json()["detail"]["code"] == "repository_not_connected"

            # 9. GitHub permission denied -> 403 repository_not_connected.
            repo.is_active = True
            mock_gh.repo_error = PermissionDenied("denied", status_code=403)
            denied_res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": "key-denied"},
                json={"repository_id": str(repo.id), "issue_number": 42},
            )
            assert denied_res.status_code == 403
            assert denied_res.json()["detail"]["code"] == "repository_not_connected"
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


# ---------------------------------------------------------------------------
# Postgres-backed integration test with mocked GitHubClient
# ---------------------------------------------------------------------------


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL or DATABASE_URL must be set to run task ingestion DB tests",
        )
    return url


@pytest_asyncio.fixture
async def task_db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(_get_test_database_url(), pool_pre_ping=True)
    try:
        async with engine.connect() as conn:
            outer_tx = await conn.begin()
            session = AsyncSession(
                bind=conn,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                yield session
            finally:
                await session.close()
                await outer_tx.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_create_task_persists_snapshot_and_events_in_postgres(
    tmp_path: Path,
    task_db_session: AsyncSession,
) -> None:
    dev_email = f"task-ing-{uuid.uuid4().hex[:8]}@example.com"
    user = User(email=dev_email)
    task_db_session.add(user)
    await task_db_session.flush()

    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    task_db_session.add(installation)
    await task_db_session.flush()

    repo = Repository(
        installation_id=installation.id,
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        owner="acme",
        name="widget",
        is_active=True,
    )
    task_db_session.add(repo)
    await task_db_session.flush()

    mock_gh = MockTaskGitHubClient(
        repos={("acme", "widget"): _remote_repo(language="Python")},
        issues={("acme", "widget", 7): _remote_issue(7, title="Real issue", comments_count=1)},
        comments={("acme", "widget", 7): [_remote_comment(1, "Repro confirmed")]},
    )

    app = create_app(
        settings=_make_settings(
            tmp_path,
            dev_email=dev_email,
            db_url=_get_test_database_url(),
        )
    )

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield task_db_session

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_optional_github_client] = lambda: mock_gh
    pg_enqueuer = _FakeIngestionEnqueuer()
    app.dependency_overrides[get_task_enqueuer] = lambda: pg_enqueuer
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": f"pg-task-{uuid.uuid4().hex}"},
                json={"repository_id": str(repo.id), "issue_number": 7},
            )
            assert res.status_code == 201
            task_id = uuid.UUID(res.json()["id"])

            replay = await client.post(
                "/api/v1/tasks",
                headers={"Idempotency-Key": res.json()["idempotency_key"]},
                json={"repository_id": str(repo.id), "issue_number": 7},
            )
            assert replay.status_code == 200
            assert len(mock_gh.calls) == 3  # get_repository, get_issue, list_issue_comments once

        run = (
            await task_db_session.execute(select(TaskRun).where(TaskRun.task_id == task_id))
        ).scalar_one()
        assert run.status == TaskStatus.QUEUED

        artifact = (
            await task_db_session.execute(select(Artifact).where(Artifact.run_id == run.id))
        ).scalar_one()
        assert artifact.artifact_type == "issue_snapshot"
        assert artifact.artifact_metadata["untrusted"] is True

        events = (
            (
                await task_db_session.execute(
                    select(AgentEvent)
                    .where(AgentEvent.run_id == run.id)
                    .order_by(AgentEvent.created_at.asc()),
                )
            )
            .scalars()
            .all()
        )
        assert [event.event_type for event in events] == [
            "task_created",
            "issue_ingested",
            "task_queued",
        ]
    finally:
        app.state.task_enqueuer.close()
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
