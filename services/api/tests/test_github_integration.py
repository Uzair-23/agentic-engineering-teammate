from __future__ import annotations

import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from github_client import (
    GitHubInstallation as RemoteInstallation,
)
from github_client import (
    GitHubRepository as RemoteRepository,
)
from github_client import (
    NotFound,
    PaginatedRepositories,
    Upstream,
)
from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn, SecretStr
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from app.api.deps import get_github_client, get_redis_client
from app.core.config import Settings
from app.core.logging import redact_sensitive_fields
from app.db.session import get_db_session
from app.main import create_app
from app.models import GitHubInstallation, Repository, User
from app.services.github_state import (
    INSTALL_STATE_TTL_SECONDS,
    InvalidInstallStateError,
    consume_install_state,
    issue_install_state,
)
from app.services.github_sync import sync_installation_repositories


class FakeRedis:
    """In-memory async Redis subset for deterministic single-use state testing."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[str, int | None]] = {}
        self.now: int = int(time.time())

    async def set(self, name: str, value: str, *, ex: int | None = None) -> bool:
        expires_at = self.now + ex if ex is not None else None
        self._store[name] = (value, expires_at)
        return True

    async def getdel(self, name: str) -> bytes | None:
        entry = self._store.pop(name, None)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and self.now > expires_at:
            return None
        return value.encode("utf-8")

    async def aclose(self) -> None:
        return None


class MockGitHubClient:
    """Deterministic mocked read-only GitHub client for connect & sync tests."""

    def __init__(
        self,
        *,
        installations: dict[int, RemoteInstallation] | None = None,
        repo_pages: dict[int, list[PaginatedRepositories]] | None = None,
        install_error: Exception | None = None,
        list_repos_error: Exception | None = None,
    ) -> None:
        self.installations = installations or {}
        self.repo_pages = repo_pages or {}
        self.install_error = install_error
        self.list_repos_error = list_repos_error
        self.get_installation_calls: list[int] = []
        self.list_repos_calls: list[tuple[int, int, int]] = []

    async def get_installation(self, installation_id: int) -> RemoteInstallation:
        self.get_installation_calls.append(installation_id)
        if self.install_error is not None:
            raise self.install_error
        if installation_id not in self.installations:
            raise NotFound("Installation not found", status_code=404)
        return self.installations[installation_id]

    async def list_installation_repositories(
        self,
        installation_id: int,
        *,
        page: int = 1,
        per_page: int = 30,
    ) -> PaginatedRepositories:
        self.list_repos_calls.append((installation_id, page, per_page))
        if self.list_repos_error is not None:
            raise self.list_repos_error
        pages = self.repo_pages.get(installation_id, [])
        if 1 <= page <= len(pages):
            return pages[page - 1]
        return PaginatedRepositories(
            items=[],
            total_count=0,
            page=page,
            per_page=per_page,
            has_next=False,
        )

    async def aclose(self) -> None:
        return None


def _make_github_settings(
    tmp_path: Path,
    *,
    enabled: bool = True,
    dev_email: str = "dev-user@example.com",
    db_url: str = "postgresql+asyncpg://user:pass@localhost:5432/app",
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
    )


def _remote_repo(
    repo_id: int,
    name: str,
    *,
    owner: str = "acme",
    default_branch: str = "main",
    language: str | None = "Python",
    private: bool = False,
    size_kb: int = 256,
    archived: bool = False,
) -> RemoteRepository:
    return RemoteRepository(
        id=repo_id,
        owner=owner,
        name=name,
        full_name=f"{owner}/{name}",
        private=private,
        default_branch=default_branch,
        language=language,
        size_kb=size_kb,
        archived=archived,
        disabled=False,
    )


# ---------------------------------------------------------------------------
# Pure unit tests (no external DB or Redis required)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_install_state_issue_and_single_use_consume() -> None:
    redis = cast(Redis, FakeRedis())
    secret = SecretStr("state-signing-secret-at-least-32-bytes")
    user_id = uuid.uuid4()
    issued_at = 1_760_000_000

    state = await issue_install_state(redis, secret, user_id, now=issued_at)
    consumed_uid = await consume_install_state(
        redis,
        secret,
        state,
        now=issued_at + INSTALL_STATE_TTL_SECONDS,
    )
    assert consumed_uid == user_id

    # Reusing the same state token fails because the nonce was deleted from Redis.
    with pytest.raises(InvalidInstallStateError):
        await consume_install_state(redis, secret, state, now=issued_at + 10)


@pytest.mark.asyncio
async def test_install_state_rejects_tampered_and_expired_tokens() -> None:
    redis = cast(Redis, FakeRedis())
    secret = SecretStr("state-signing-secret-at-least-32-bytes")
    user_id = uuid.uuid4()
    issued_at = 1_760_000_000

    state = await issue_install_state(redis, secret, user_id, now=issued_at)
    payload_b64, sig_b64 = state.split(".")
    flipped_char = "A" if sig_b64[0] != "A" else "B"
    tampered = f"{payload_b64}.{flipped_char}{sig_b64[1:]}"

    with pytest.raises(InvalidInstallStateError):
        await consume_install_state(redis, secret, tampered, now=issued_at + 10)

    with pytest.raises(InvalidInstallStateError):
        await consume_install_state(redis, secret, "not-a-valid-token", now=issued_at + 10)

    with pytest.raises(InvalidInstallStateError):
        await consume_install_state(
            redis,
            secret,
            state,
            now=issued_at + INSTALL_STATE_TTL_SECONDS + 1,
        )


@pytest.mark.asyncio
async def test_github_routes_return_404_when_integration_disabled(tmp_path: Path) -> None:
    settings = _make_github_settings(tmp_path, enabled=False)
    app = create_app(settings=settings)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res_url = await client.get("/api/v1/github/install-url")
            res_cb = await client.get("/api/v1/github/callback", params={"state": "abc"})
            res_sync = await client.post(f"/api/v1/github/installations/{uuid.uuid4()}/sync")

        assert res_url.status_code == 404
        assert res_cb.status_code == 404
        assert res_sync.status_code == 404
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


# ---------------------------------------------------------------------------
# Postgres-backed integration tests with mocked GitHubClient & FakeRedis
# ---------------------------------------------------------------------------


def _get_test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL or DATABASE_URL must be set to run GitHub API integration tests",
        )
    return url


@pytest_asyncio.fixture
async def github_db_session() -> AsyncIterator[AsyncSession]:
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


def _build_github_test_app(
    tmp_path: Path,
    session: AsyncSession,
    redis: FakeRedis,
    mock_gh: MockGitHubClient,
    dev_email: str,
) -> FastAPI:
    settings = _make_github_settings(
        tmp_path,
        enabled=True,
        dev_email=dev_email,
        db_url=_get_test_database_url(),
    )
    app = create_app(settings=settings)

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_redis_client] = lambda: redis
    app.dependency_overrides[get_github_client] = lambda: mock_gh
    return app


@pytest.mark.asyncio
async def test_install_url_and_callback_connect_and_sync_flow(
    tmp_path: Path,
    github_db_session: AsyncSession,
) -> None:
    dev_email = f"gh-{uuid.uuid4().hex[:8]}@example.com"
    user = User(email=dev_email)
    github_db_session.add(user)
    await github_db_session.flush()

    gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_1 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_2 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    mock_gh = MockGitHubClient(
        installations={
            gh_inst_id: RemoteInstallation(
                id=gh_inst_id,
                account_login="acme-org",
                account_type="Organization",
                permissions={"issues": "read", "contents": "read"},
                repository_selection="selected",
                suspended_at=None,
            )
        },
        repo_pages={
            gh_inst_id: [
                PaginatedRepositories(
                    items=[_remote_repo(repo_id_1, "api-core", size_kb=100)],
                    total_count=2,
                    page=1,
                    per_page=100,
                    has_next=True,
                ),
                PaginatedRepositories(
                    items=[_remote_repo(repo_id_2, "cli-tool", private=True, language="Python")],
                    total_count=2,
                    page=2,
                    per_page=100,
                    has_next=False,
                ),
            ]
        },
    )
    redis = FakeRedis()
    app = _build_github_test_app(tmp_path, github_db_session, redis, mock_gh, dev_email)
    transport = httpx.ASGITransport(app=app)

    try:
        with capture_logs() as raw_logs:
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                follow_redirects=False,
            ) as client:
                url_res = await client.get("/api/v1/github/install-url")
                assert url_res.status_code == 200
                url_body = url_res.json()
                assert url_body["expires_in_seconds"] == 600

                parsed = urlparse(url_body["install_url"])
                assert parsed.scheme == "https"
                assert parsed.netloc == "github.com"
                assert parsed.path == "/apps/teammate-test-app/installations/new"
                state = parse_qs(parsed.query)["state"][0]

                cb_res = await client.get(
                    "/api/v1/github/callback",
                    params={
                        "installation_id": gh_inst_id,
                        "setup_action": "install",
                        "state": state,
                    },
                )
                assert cb_res.status_code == 302
                assert (
                    cb_res.headers["location"] == "http://localhost:3000/repositories?connected=1"
                )

                # Reusing the same state must return 400.
                replay_res = await client.get(
                    "/api/v1/github/callback",
                    params={
                        "installation_id": gh_inst_id,
                        "setup_action": "install",
                        "state": state,
                    },
                )
                assert replay_res.status_code == 400

                # Richer fields returned from GET /api/v1/repositories.
                repos_res = await client.get("/api/v1/repositories")
                assert repos_res.status_code == 200
                repos_body = repos_res.json()
                assert repos_body["total"] == 2
                by_name = {item["name"]: item for item in repos_body["items"]}
                assert by_name["api-core"]["github_repo_id"] == repo_id_1
                assert by_name["api-core"]["size_kb"] == 100
                assert by_name["api-core"]["is_active"] is True
                assert by_name["cli-tool"]["is_private"] is True
                assert by_name["cli-tool"]["language"] == "Python"

        assert mock_gh.get_installation_calls == [gh_inst_id]
        assert mock_gh.list_repos_calls == [(gh_inst_id, 1, 100), (gh_inst_id, 2, 100)]

        # Verify structured logs emitted without any secrets/tokens.
        logged_events = [entry.get("event") for entry in raw_logs]
        assert "github_install_url_created" in logged_events
        assert "github_sync_started" in logged_events
        assert "github_sync_completed" in logged_events
        assert "github_installation_connected" in logged_events
        for entry in raw_logs:
            redacted = redact_sensitive_fields(None, "info", dict(entry))
            serialized = str(redacted)
            assert "state-signing-secret" not in serialized
            assert "whsec-" not in serialized
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_callback_rejects_bad_state_and_redirects_on_github_failure(
    tmp_path: Path,
    github_db_session: AsyncSession,
) -> None:
    dev_email = f"gh-err-{uuid.uuid4().hex[:8]}@example.com"
    user = User(email=dev_email)
    github_db_session.add(user)
    await github_db_session.flush()

    mock_gh = MockGitHubClient(install_error=Upstream("GitHub unavailable", status_code=503))
    redis = FakeRedis()
    app = _build_github_test_app(tmp_path, github_db_session, redis, mock_gh, dev_email)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            follow_redirects=False,
        ) as client:
            bad_state_res = await client.get(
                "/api/v1/github/callback",
                params={"installation_id": 123, "setup_action": "install", "state": "bad.sig"},
            )
            assert bad_state_res.status_code == 400

            url_res = await client.get("/api/v1/github/install-url")
            state = parse_qs(urlparse(url_res.json()["install_url"]).query)["state"][0]

            fail_res = await client.get(
                "/api/v1/github/callback",
                params={"installation_id": 123, "setup_action": "install", "state": state},
            )
            assert fail_res.status_code == 302
            assert (
                fail_res.headers["location"]
                == "http://localhost:3000/repositories?error=github_upstream_error"
            )
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_sync_idempotency_deactivation_manual_sync_and_repo_filtering(
    tmp_path: Path,
    github_db_session: AsyncSession,
) -> None:
    dev_email = f"gh-sync-{uuid.uuid4().hex[:8]}@example.com"
    user = User(email=dev_email)
    github_db_session.add(user)
    await github_db_session.flush()

    gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    deleted_gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_1 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_2 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    deleted_repo_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")

    active_inst = GitHubInstallation(
        user_id=user.id,
        installation_id=gh_inst_id,
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    deleted_inst = GitHubInstallation(
        user_id=user.id,
        installation_id=deleted_gh_inst_id,
        account_login="old-org",
        account_type="Organization",
        permissions={"issues": "read"},
        deleted_at=datetime.now(UTC),
    )
    github_db_session.add_all([active_inst, deleted_inst])
    await github_db_session.flush()

    github_db_session.add(
        Repository(
            installation_id=deleted_inst.id,
            github_repo_id=deleted_repo_id,
            owner="old-org",
            name="archived-service",
            is_active=True,
        )
    )
    await github_db_session.flush()

    mock_gh = MockGitHubClient(
        installations={
            gh_inst_id: RemoteInstallation(
                id=gh_inst_id,
                account_login="acme",
                account_type="Organization",
                permissions={"issues": "read", "contents": "read"},
            )
        },
        repo_pages={
            gh_inst_id: [
                PaginatedRepositories(
                    items=[
                        _remote_repo(repo_id_1, "svc-one"),
                        _remote_repo(repo_id_2, "svc-two"),
                    ],
                    total_count=2,
                    page=1,
                    per_page=100,
                    has_next=False,
                )
            ]
        },
    )

    # First sync and idempotent repeat sync.
    first = await sync_installation_repositories(github_db_session, mock_gh, active_inst)
    second = await sync_installation_repositories(github_db_session, mock_gh, active_inst)
    assert first.synced_count == 2
    assert first.deactivated_count == 0
    assert second.synced_count == 2
    assert second.deactivated_count == 0

    # Remove svc-two and rename svc-one; manual resync via endpoint should mark svc-two inactive.
    mock_gh.repo_pages[gh_inst_id] = [
        PaginatedRepositories(
            items=[_remote_repo(repo_id_1, "svc-one-renamed", default_branch="develop")],
            total_count=1,
            page=1,
            per_page=100,
            has_next=False,
        )
    ]

    redis = FakeRedis()
    app = _build_github_test_app(tmp_path, github_db_session, redis, mock_gh, dev_email)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            sync_res = await client.post(f"/api/v1/github/installations/{active_inst.id}/sync")
            assert sync_res.status_code == 200
            sync_body: dict[str, Any] = sync_res.json()
            assert sync_body["synced_count"] == 1
            assert sync_body["deactivated_count"] == 1

            deleted_sync_res = await client.post(
                f"/api/v1/github/installations/{deleted_inst.id}/sync"
            )
            assert deleted_sync_res.status_code == 404

            repos_res = await client.get("/api/v1/repositories")
            assert repos_res.status_code == 200
            repos_body = repos_res.json()
            assert repos_body["total"] == 1
            assert repos_body["items"][0]["name"] == "svc-one-renamed"
            assert repos_body["items"][0]["default_branch"] == "develop"

        removed_row = (
            await github_db_session.execute(
                select(Repository).where(
                    Repository.installation_id == active_inst.id,
                    Repository.github_repo_id == repo_id_2,
                )
            )
        ).scalar_one()
        assert removed_row.is_active is False
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
