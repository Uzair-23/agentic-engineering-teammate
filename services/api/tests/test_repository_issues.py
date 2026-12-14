from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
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
    NotFound,
    PaginatedIssues,
    PermissionDenied,
    RateLimited,
    Upstream,
)
from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn, SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import get_current_user, get_github_client
from app.api.v1.repositories import _raise_http_for_github_error, _truncate_text
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import GitHubInstallation, Repository, User
from app.schemas import (
    RepositoryIssueCommentRead,
    RepositoryIssueDetailRead,
    RepositoryIssueSummaryRead,
)


class MockIssueGitHubClient:
    """Mocked read-only GitHub client for repository issue endpoints."""

    def __init__(
        self,
        *,
        issue_pages: dict[tuple[str, str, str, int], PaginatedIssues] | None = None,
        issues: dict[tuple[str, str, int], RemoteIssue] | None = None,
        comments: dict[tuple[str, str, int], list[RemoteComment]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.issue_pages = issue_pages or {}
        self.issues = issues or {}
        self.comments = comments or {}
        self.error = error
        self.list_issues_calls: list[tuple[int, str, str, str, int, int]] = []
        self.get_issue_calls: list[tuple[int, str, str, int]] = []
        self.list_comments_calls: list[tuple[int, str, str, int, int]] = []

    async def list_issues(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        *,
        state: Literal["open", "closed", "all"] = "open",
        page: int = 1,
        per_page: int = 30,
    ) -> PaginatedIssues:
        self.list_issues_calls.append((installation_id, owner, repo, state, page, per_page))
        if self.error is not None:
            raise self.error
        key = (owner, repo, state, page)
        if key in self.issue_pages:
            return self.issue_pages[key]
        return PaginatedIssues(items=[], page=page, per_page=per_page, has_next=False)

    async def get_issue(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> RemoteIssue:
        self.get_issue_calls.append((installation_id, owner, repo, issue_number))
        if self.error is not None:
            raise self.error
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
        self.list_comments_calls.append((installation_id, owner, repo, issue_number, max_comments))
        if self.error is not None:
            raise self.error
        return self.comments.get((owner, repo, issue_number), [])[:max_comments]


class _FakeResult:
    def __init__(self, first_row: tuple[Repository, GitHubInstallation] | None) -> None:
        self._first_row = first_row

    def first(self) -> tuple[Repository, GitHubInstallation] | None:
        return self._first_row


class FakeIssueLookupSession:
    """In-memory AsyncSession stub returning a single (Repository, GitHubInstallation) row."""

    def __init__(self, row: tuple[Repository, GitHubInstallation] | None) -> None:
        self._row = row

    async def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
        return _FakeResult(self._row)


def _make_settings(
    tmp_path: Path,
    *,
    enabled: bool = True,
    dev_email: str = "dev-user@example.com",
    db_url: str = "postgresql+asyncpg://user:pass@localhost:5432/app",
    max_comments: int = 3,
    max_body_chars: int = 20,
) -> Settings:
    pem_path = tmp_path / "github-app.pem"
    pem_path.write_text("placeholder-test-pem", encoding="utf-8")
    if not enabled:
        return Settings(
            ENVIRONMENT="test",
            LOG_LEVEL="INFO",
            DATABASE_URL=PostgresDsn(db_url),
            REDIS_URL=RedisDsn("redis://localhost:6379/1"),
            CORS_ORIGINS=["http://localhost:3000"],
            DEV_USER_EMAIL=dev_email,
            GITHUB_INTEGRATION_ENABLED=False,
        )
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
    )


def _remote_issue(
    number: int,
    *,
    title: str = "Bug in parser",
    body: str | None = "Body text",
    state: Literal["open", "closed"] = "open",
    comments_count: int = 2,
) -> RemoteIssue:
    return RemoteIssue(
        id=1000 + number,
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


def _remote_comment(comment_id: int, body: str, *, author: str | None = "alice") -> RemoteComment:
    return RemoteComment(
        id=comment_id,
        body=body,
        author_login=author,
        created_at=datetime(2026, 12, 2, 10, comment_id, tzinfo=UTC),
        updated_at=datetime(2026, 12, 2, 10, comment_id, tzinfo=UTC),
    )


# ---------------------------------------------------------------------------
# Pure unit tests (no external DB or Redis required)
# ---------------------------------------------------------------------------


def test_issue_schemas_document_untrusted_data() -> None:
    for schema_cls in (
        RepositoryIssueSummaryRead,
        RepositoryIssueDetailRead,
        RepositoryIssueCommentRead,
    ):
        assert schema_cls.__doc__ is not None
        assert "untrusted" in schema_cls.__doc__.lower()


def test_truncate_text_and_github_error_mapping() -> None:
    assert _truncate_text("hello", 10) == ("hello", False)
    assert _truncate_text("hello world", 5) == ("hello", True)

    with pytest.raises(HTTPException) as not_found_exc:
        _raise_http_for_github_error(NotFound("missing", status_code=404))
    assert not_found_exc.value.status_code == 404

    with pytest.raises(HTTPException) as rate_exc:
        _raise_http_for_github_error(
            RateLimited("rate limited", status_code=429, retry_after_seconds=12.2),
        )
    assert rate_exc.value.status_code == 429
    assert rate_exc.value.headers == {"Retry-After": "13"}

    future_reset = datetime.now(UTC) + timedelta(seconds=45)
    with pytest.raises(HTTPException) as reset_exc:
        _raise_http_for_github_error(
            RateLimited("rate limited", status_code=403, reset_at=future_reset),
        )
    assert reset_exc.value.status_code == 429
    assert reset_exc.value.headers is not None
    assert int(reset_exc.value.headers["Retry-After"]) >= 1

    with pytest.raises(HTTPException) as perm_exc:
        _raise_http_for_github_error(PermissionDenied("denied", status_code=403))
    assert perm_exc.value.status_code == 403
    assert "Issues: Read" in str(perm_exc.value.detail)

    with pytest.raises(HTTPException) as upstream_exc:
        _raise_http_for_github_error(Upstream("503", status_code=503))
    assert upstream_exc.value.status_code == 502


@pytest.mark.asyncio
async def test_issue_routes_return_404_when_github_disabled(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path, enabled=False))
    transport = httpx.ASGITransport(app=app)
    repo_id = uuid.uuid4()
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            list_res = await client.get(f"/api/v1/repositories/{repo_id}/issues")
            detail_res = await client.get(f"/api/v1/repositories/{repo_id}/issues/1")
        assert list_res.status_code == 404
        assert detail_res.status_code == 404
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_issue_endpoints_unit_list_detail_truncation_and_error_mapping(
    tmp_path: Path,
) -> None:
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

    mock_gh = MockIssueGitHubClient(
        issue_pages={
            ("acme", "widget", "closed", 2): PaginatedIssues(
                items=[_remote_issue(15, state="closed", comments_count=1)],
                page=2,
                per_page=30,
                has_next=True,
            )
        },
        issues={
            ("acme", "widget", 15): _remote_issue(
                15,
                body="0123456789abcdefghijEXTRA",
                state="closed",
                comments_count=4,
            )
        },
        comments={
            ("acme", "widget", 15): [
                _remote_comment(1, "Short comment"),
                _remote_comment(2, "0123456789abcdefghijOVERFLOW"),
                _remote_comment(3, "Third comment"),
                _remote_comment(4, "Fourth comment should be dropped by ISSUE_MAX_COMMENTS"),
            ]
        },
    )

    app = create_app(
        settings=_make_settings(tmp_path, enabled=True, max_comments=3, max_body_chars=20),
    )

    async def _override_db() -> AsyncIterator[object]:
        yield FakeIssueLookupSession((repo, installation))

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_github_client] = lambda: mock_gh
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            list_res = await client.get(
                f"/api/v1/repositories/{repo.id}/issues",
                params={"state": "closed", "page": 2},
            )
            assert list_res.status_code == 200
            list_body: dict[str, Any] = list_res.json()
            assert list_body["page"] == 2
            assert list_body["has_next"] is True
            assert len(list_body["items"]) == 1
            item = list_body["items"][0]
            assert item["number"] == 15
            assert item["author"] == "octocat"
            assert item["comments_count"] == 1
            assert item["labels"] == [{"name": "bug", "color": "d73a4a"}]

            detail_res = await client.get(f"/api/v1/repositories/{repo.id}/issues/15")
            assert detail_res.status_code == 200
            detail_body: dict[str, Any] = detail_res.json()
            assert detail_body["number"] == 15
            assert detail_body["body"] == "0123456789abcdefghij"
            assert detail_body["body_truncated"] is True
            assert detail_body["comments_truncated"] is True
            assert len(detail_body["comments"]) == 3
            assert detail_body["comments"][0]["truncated"] is False
            assert detail_body["comments"][1]["body"] == "0123456789abcdefghij"
            assert detail_body["comments"][1]["truncated"] is True

            # Rate-limit error returns 429 with Retry-After.
            mock_gh.error = RateLimited("limit", status_code=429, retry_after_seconds=42.0)
            rl_res = await client.get(f"/api/v1/repositories/{repo.id}/issues")
            assert rl_res.status_code == 429
            assert rl_res.headers["Retry-After"] == "42"

            # Missing / inactive repo returns 404 without calling GitHub.
            app.dependency_overrides[get_db_session] = lambda: FakeIssueLookupSession(None)
            mock_gh.error = None
            missing_repo_res = await client.get(f"/api/v1/repositories/{uuid.uuid4()}/issues")
            assert missing_repo_res.status_code == 404
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


# ---------------------------------------------------------------------------
# Postgres-backed integration tests with mocked GitHubClient
# ---------------------------------------------------------------------------


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL or DATABASE_URL must be set to run repository issue DB tests",
        )
    return url


@pytest_asyncio.fixture
async def issue_db_session() -> AsyncIterator[AsyncSession]:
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
async def test_repository_issues_enforce_active_ownership_and_error_codes(
    tmp_path: Path,
    issue_db_session: AsyncSession,
) -> None:
    dev_email = f"iss-{uuid.uuid4().hex[:8]}@example.com"
    other_email = f"iss-other-{uuid.uuid4().hex[:8]}@example.com"
    user = User(email=dev_email)
    other_user = User(email=other_email)
    issue_db_session.add_all([user, other_user])
    await issue_db_session.flush()

    active_inst = GitHubInstallation(
        user_id=user.id,
        installation_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    deleted_inst = GitHubInstallation(
        user_id=user.id,
        installation_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        account_login="deleted-org",
        account_type="Organization",
        permissions={"issues": "read"},
        deleted_at=datetime.now(UTC),
    )
    other_inst = GitHubInstallation(
        user_id=other_user.id,
        installation_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        account_login="other-org",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    issue_db_session.add_all([active_inst, deleted_inst, other_inst])
    await issue_db_session.flush()

    active_repo = Repository(
        installation_id=active_inst.id,
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        owner="acme",
        name="active-svc",
        is_active=True,
    )
    inactive_repo = Repository(
        installation_id=active_inst.id,
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        owner="acme",
        name="inactive-svc",
        is_active=False,
    )
    deleted_inst_repo = Repository(
        installation_id=deleted_inst.id,
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        owner="deleted-org",
        name="gone-svc",
        is_active=True,
    )
    other_repo = Repository(
        installation_id=other_inst.id,
        github_repo_id=int.from_bytes(uuid.uuid4().bytes[:6], "big"),
        owner="other-org",
        name="foreign-svc",
        is_active=True,
    )
    issue_db_session.add_all([active_repo, inactive_repo, deleted_inst_repo, other_repo])
    await issue_db_session.flush()

    mock_gh = MockIssueGitHubClient(
        issue_pages={
            ("acme", "active-svc", "open", 1): PaginatedIssues(
                items=[_remote_issue(10, title="Fix timeout")],
                page=1,
                per_page=30,
                has_next=False,
            )
        }
    )

    settings = _make_settings(
        tmp_path,
        enabled=True,
        dev_email=dev_email,
        db_url=_get_test_database_url(),
    )
    app = create_app(settings=settings)

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield issue_db_session

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_github_client] = lambda: mock_gh
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ok_res = await client.get(f"/api/v1/repositories/{active_repo.id}/issues")
            assert ok_res.status_code == 200
            assert ok_res.json()["items"][0]["number"] == 10

            for blocked_repo in (inactive_repo, deleted_inst_repo, other_repo):
                res = await client.get(f"/api/v1/repositories/{blocked_repo.id}/issues")
                assert res.status_code == 404

            # Permission denied -> 403 actionable message.
            mock_gh.error = PermissionDenied("forbidden", status_code=403)
            perm_res = await client.get(f"/api/v1/repositories/{active_repo.id}/issues/10")
            assert perm_res.status_code == 403
            assert "Issues: Read" in perm_res.json()["detail"]

            # Upstream error -> 502.
            mock_gh.error = Upstream("upstream 502", status_code=502)
            up_res = await client.get(f"/api/v1/repositories/{active_repo.id}/issues")
            assert up_res.status_code == 502
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
