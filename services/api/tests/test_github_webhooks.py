from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from github_client import GitHubRepository as RemoteRepository
from github_client import PaginatedRepositories, Upstream
from pydantic import AnyHttpUrl, PostgresDsn, RedisDsn, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from structlog.testing import capture_logs

from app.api.deps import get_github_client
from app.core.config import Settings
from app.db.session import get_db_session
from app.main import create_app
from app.models import (
    GitHubInstallation,
    Repository,
    User,
    WebhookDelivery,
    WebhookDeliveryStatus,
)
from app.services.github_webhooks import (
    MAX_WEBHOOK_BODY_BYTES,
    process_github_webhook,
    verify_github_signature,
)

WEBHOOK_SECRET = "whsec-super-secret-webhook-key"


class MockWebhookGitHubClient:
    """Mocked GitHub client for webhook repository sync tests."""

    def __init__(
        self,
        *,
        repo_pages: dict[int, list[PaginatedRepositories]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.repo_pages = repo_pages or {}
        self.error = error
        self.calls: list[tuple[int, int, int]] = []

    async def list_installation_repositories(
        self,
        installation_id: int,
        *,
        page: int = 1,
        per_page: int = 30,
    ) -> PaginatedRepositories:
        self.calls.append((installation_id, page, per_page))
        if self.error is not None:
            raise self.error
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


class DummySession:
    """Session sentinel ensuring rejected webhook requests never touch the DB."""

    async def execute(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("Database must not be accessed for rejected webhook requests")


def _sign_body(raw_body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_settings(
    tmp_path: Path,
    *,
    enabled: bool = True,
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
            DEV_USER_EMAIL="dev-user@example.com",
            GITHUB_INTEGRATION_ENABLED=False,
        )
    return Settings(
        ENVIRONMENT="test",
        LOG_LEVEL="INFO",
        DATABASE_URL=PostgresDsn(db_url),
        REDIS_URL=RedisDsn("redis://localhost:6379/1"),
        CORS_ORIGINS=["http://localhost:3000"],
        DEV_USER_EMAIL="dev-user@example.com",
        GITHUB_INTEGRATION_ENABLED=True,
        GITHUB_APP_ID=99999,
        GITHUB_APP_SLUG="teammate-test-app",
        GITHUB_APP_PRIVATE_KEY_PATH=pem_path,
        GITHUB_WEBHOOK_SECRET=SecretStr(WEBHOOK_SECRET),
        STATE_SIGNING_SECRET=SecretStr("state-signing-secret-at-least-32-bytes"),
        WEB_BASE_URL=AnyHttpUrl("http://localhost:3000"),
    )


def _remote_repo(repo_id: int, name: str, *, owner: str = "acme") -> RemoteRepository:
    return RemoteRepository(
        id=repo_id,
        owner=owner,
        name=name,
        full_name=f"{owner}/{name}",
        private=False,
        default_branch="main",
        language="Python",
        size_kb=128,
        archived=False,
        disabled=False,
    )


# ---------------------------------------------------------------------------
# Pure unit tests (no external DB or Redis required)
# ---------------------------------------------------------------------------


def test_verify_github_signature_unit() -> None:
    secret = SecretStr(WEBHOOK_SECRET)
    body = b'{"zen":"Keep it logically awesome."}'
    valid_sig = _sign_body(body)

    assert verify_github_signature(secret, body, valid_sig) is True
    assert verify_github_signature(secret, body + b" ", valid_sig) is False
    assert verify_github_signature(secret, body, None) is False
    assert verify_github_signature(secret, body, "sha1=deadbeef") is False
    assert verify_github_signature(secret, body, "sha256=bad") is False


@pytest.mark.asyncio
async def test_webhook_returns_404_when_integration_disabled(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path, enabled=False))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.post("/api/v1/webhooks/github", content=b"{}")
        assert res.status_code == 404
    finally:
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_rejects_missing_invalid_signature_and_tampered_body(
    tmp_path: Path,
) -> None:
    app = create_app(settings=_make_settings(tmp_path, enabled=True))

    async def _override_db() -> AsyncIterator[object]:
        yield DummySession()

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_github_client] = lambda: MockWebhookGitHubClient()
    transport = httpx.ASGITransport(app=app)

    original_body = b'{"zen":"Keep it logically awesome."}'
    valid_sig = _sign_body(original_body)
    bad_sig = "sha256=" + ("0" * 64)

    try:
        with capture_logs() as raw_logs:
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                # Missing signature (even with non-JSON body: verified before JSON parse).
                missing_res = await client.post(
                    "/api/v1/webhooks/github",
                    headers={
                        "X-GitHub-Delivery": "deliv-missing",
                        "X-GitHub-Event": "ping",
                    },
                    content=b"not-json{{{",
                )
                assert missing_res.status_code == 401

                # Invalid signature.
                invalid_res = await client.post(
                    "/api/v1/webhooks/github",
                    headers={
                        "X-Hub-Signature-256": bad_sig,
                        "X-GitHub-Delivery": "deliv-invalid",
                        "X-GitHub-Event": "ping",
                    },
                    content=original_body,
                )
                assert invalid_res.status_code == 401

                # Tampered body with valid signature for original body.
                tampered_res = await client.post(
                    "/api/v1/webhooks/github",
                    headers={
                        "X-Hub-Signature-256": valid_sig,
                        "X-GitHub-Delivery": "deliv-tampered",
                        "X-GitHub-Event": "ping",
                    },
                    content=b'{"zen":"Tampered payload"}',
                )
                assert tampered_res.status_code == 401

        serialized_logs = str(raw_logs)
        assert WEBHOOK_SECRET not in serialized_logs
        assert bad_sig not in serialized_logs
        assert valid_sig not in serialized_logs
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_rejects_oversized_body_with_413(tmp_path: Path) -> None:
    app = create_app(settings=_make_settings(tmp_path, enabled=True))

    async def _override_db() -> AsyncIterator[object]:
        yield DummySession()

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_github_client] = lambda: MockWebhookGitHubClient()
    transport = httpx.ASGITransport(app=app)

    oversized = b"x" * (MAX_WEBHOOK_BODY_BYTES + 1)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.post(
                "/api/v1/webhooks/github",
                headers={
                    "X-Hub-Signature-256": _sign_body(oversized),
                    "X-GitHub-Delivery": "deliv-too-big",
                    "X-GitHub-Event": "ping",
                },
                content=oversized,
            )
            assert res.status_code == 413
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
            "TEST_DATABASE_URL or DATABASE_URL must be set to run webhook integration tests",
        )
    return url


@pytest_asyncio.fixture
async def webhook_db_session() -> AsyncIterator[AsyncSession]:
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


def _build_webhook_app(
    tmp_path: Path,
    session: AsyncSession,
    mock_gh: MockWebhookGitHubClient,
) -> FastAPI:
    settings = _make_settings(tmp_path, enabled=True, db_url=_get_test_database_url())
    app = create_app(settings=settings)

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield session

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_github_client] = lambda: mock_gh
    return app


async def _post_signed(
    client: httpx.AsyncClient,
    *,
    event: str,
    delivery_id: str,
    payload: dict[str, Any],
) -> httpx.Response:
    raw_body = json.dumps(payload).encode("utf-8")
    return await client.post(
        "/api/v1/webhooks/github",
        headers={
            "X-Hub-Signature-256": _sign_body(raw_body),
            "X-GitHub-Delivery": delivery_id,
            "X-GitHub-Event": event,
            "Content-Type": "application/json",
        },
        content=raw_body,
    )


@pytest.mark.asyncio
async def test_webhook_ping_and_duplicate_delivery(
    tmp_path: Path,
    webhook_db_session: AsyncSession,
) -> None:
    mock_gh = MockWebhookGitHubClient()
    app = _build_webhook_app(tmp_path, webhook_db_session, mock_gh)
    transport = httpx.ASGITransport(app=app)
    delivery_id = f"ping-{uuid.uuid4().hex}"

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first_res = await _post_signed(
                client,
                event="ping",
                delivery_id=delivery_id,
                payload={"zen": "Keep it logically awesome."},
            )
            assert first_res.status_code == 200
            assert first_res.json() == {"status": "processed"}

            dup_res = await _post_signed(
                client,
                event="ping",
                delivery_id=delivery_id,
                payload={"zen": "Keep it logically awesome."},
            )
            assert dup_res.status_code == 200
            assert dup_res.json() == {"status": "duplicate"}

        row = (
            await webhook_db_session.execute(
                select(WebhookDelivery).where(WebhookDelivery.delivery_id == delivery_id),
            )
        ).scalar_one()
        assert row.status == WebhookDeliveryStatus.PROCESSED
        assert row.processed_at is not None
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_installation_lifecycle_and_unknown_installation(
    tmp_path: Path,
    webhook_db_session: AsyncSession,
) -> None:
    user = User(email=f"wh-inst-{uuid.uuid4().hex[:8]}@example.com")
    webhook_db_session.add(user)
    await webhook_db_session.flush()

    gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=gh_inst_id,
        account_login="old-login",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    webhook_db_session.add(installation)
    await webhook_db_session.flush()

    mock_gh = MockWebhookGitHubClient(
        repo_pages={
            gh_inst_id: [
                PaginatedRepositories(
                    items=[_remote_repo(repo_id, "wh-repo")],
                    total_count=1,
                    page=1,
                    per_page=100,
                    has_next=False,
                )
            ]
        }
    )
    app = _build_webhook_app(tmp_path, webhook_db_session, mock_gh)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Unknown installation is recorded and ignored.
            unknown_res = await _post_signed(
                client,
                event="installation",
                delivery_id=f"inst-unknown-{uuid.uuid4().hex}",
                payload={"action": "created", "installation": {"id": gh_inst_id + 9999}},
            )
            assert unknown_res.status_code == 200
            assert unknown_res.json() == {"status": "ignored"}

            # installation.created updates metadata and syncs repositories.
            created_res = await _post_signed(
                client,
                event="installation",
                delivery_id=f"inst-created-{uuid.uuid4().hex}",
                payload={
                    "action": "created",
                    "installation": {
                        "id": gh_inst_id,
                        "account": {"login": "acme-updated", "type": "Organization"},
                        "permissions": {"issues": "read", "contents": "read"},
                    },
                },
            )
            assert created_res.status_code == 200
            assert created_res.json() == {"status": "processed"}

            await webhook_db_session.refresh(installation)
            assert installation.account_login == "acme-updated"
            assert installation.permissions == {"issues": "read", "contents": "read"}

            # installation.suspend sets suspended_at.
            suspend_res = await _post_signed(
                client,
                event="installation",
                delivery_id=f"inst-suspend-{uuid.uuid4().hex}",
                payload={
                    "action": "suspend",
                    "installation": {"id": gh_inst_id, "suspended_at": "2026-12-15T00:00:00Z"},
                },
            )
            assert suspend_res.status_code == 200
            assert suspend_res.json() == {"status": "processed"}
            await webhook_db_session.refresh(installation)
            assert installation.suspended_at is not None

            # installation.unsuspend clears suspended_at.
            unsuspend_res = await _post_signed(
                client,
                event="installation",
                delivery_id=f"inst-unsuspend-{uuid.uuid4().hex}",
                payload={"action": "unsuspend", "installation": {"id": gh_inst_id}},
            )
            assert unsuspend_res.status_code == 200
            assert unsuspend_res.json() == {"status": "processed"}
            await webhook_db_session.refresh(installation)
            assert installation.suspended_at is None

            # installation.deleted sets deleted_at and deactivates repositories.
            deleted_res = await _post_signed(
                client,
                event="installation",
                delivery_id=f"inst-deleted-{uuid.uuid4().hex}",
                payload={"action": "deleted", "installation": {"id": gh_inst_id}},
            )
            assert deleted_res.status_code == 200
            assert deleted_res.json() == {"status": "processed"}

            await webhook_db_session.refresh(installation)
            assert installation.deleted_at is not None
            repo_row = (
                await webhook_db_session.execute(
                    select(Repository).where(
                        Repository.installation_id == installation.id,
                        Repository.github_repo_id == repo_id,
                    ),
                )
            ).scalar_one()
            assert repo_row.is_active is False
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_installation_repositories_and_ignored_events(
    tmp_path: Path,
    webhook_db_session: AsyncSession,
) -> None:
    user = User(email=f"wh-repos-{uuid.uuid4().hex[:8]}@example.com")
    webhook_db_session.add(user)
    await webhook_db_session.flush()

    gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_1 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    repo_id_2 = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=gh_inst_id,
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    webhook_db_session.add(installation)
    await webhook_db_session.flush()

    mock_gh = MockWebhookGitHubClient(
        repo_pages={
            gh_inst_id: [
                PaginatedRepositories(
                    items=[_remote_repo(repo_id_1, "svc-a"), _remote_repo(repo_id_2, "svc-b")],
                    total_count=2,
                    page=1,
                    per_page=100,
                    has_next=False,
                )
            ]
        }
    )
    app = _build_webhook_app(tmp_path, webhook_db_session, mock_gh)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            added_res = await _post_signed(
                client,
                event="installation_repositories",
                delivery_id=f"repos-added-{uuid.uuid4().hex}",
                payload={"action": "added", "installation": {"id": gh_inst_id}},
            )
            assert added_res.status_code == 200
            assert added_res.json() == {"status": "processed"}

            # Simulate removal of svc-b.
            mock_gh.repo_pages[gh_inst_id] = [
                PaginatedRepositories(
                    items=[_remote_repo(repo_id_1, "svc-a")],
                    total_count=1,
                    page=1,
                    per_page=100,
                    has_next=False,
                )
            ]
            removed_res = await _post_signed(
                client,
                event="installation_repositories",
                delivery_id=f"repos-removed-{uuid.uuid4().hex}",
                payload={"action": "removed", "installation": {"id": gh_inst_id}},
            )
            assert removed_res.status_code == 200
            assert removed_res.json() == {"status": "processed"}

            # issues and other events are recorded as ignored.
            issues_delivery_id = f"issues-{uuid.uuid4().hex}"
            issues_res = await _post_signed(
                client,
                event="issues",
                delivery_id=issues_delivery_id,
                payload={"action": "opened", "installation": {"id": gh_inst_id}},
            )
            assert issues_res.status_code == 200
            assert issues_res.json() == {"status": "ignored"}

        removed_repo = (
            await webhook_db_session.execute(
                select(Repository).where(
                    Repository.installation_id == installation.id,
                    Repository.github_repo_id == repo_id_2,
                ),
            )
        ).scalar_one()
        assert removed_repo.is_active is False

        issues_row = (
            await webhook_db_session.execute(
                select(WebhookDelivery).where(WebhookDelivery.delivery_id == issues_delivery_id),
            )
        ).scalar_one()
        assert issues_row.status == WebhookDeliveryStatus.IGNORED
        assert issues_row.processed_at is not None
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_crash_does_not_persist_unprocessed_delivery_and_sync_error_marks_failed(
    tmp_path: Path,
    webhook_db_session: AsyncSession,
) -> None:
    user = User(email=f"wh-crash-{uuid.uuid4().hex[:8]}@example.com")
    webhook_db_session.add(user)
    await webhook_db_session.flush()

    gh_inst_id = int.from_bytes(uuid.uuid4().bytes[:6], "big")
    installation = GitHubInstallation(
        user_id=user.id,
        installation_id=gh_inst_id,
        account_login="acme",
        account_type="Organization",
        permissions={"issues": "read"},
    )
    webhook_db_session.add(installation)
    await webhook_db_session.flush()

    crash_client = MockWebhookGitHubClient(error=RuntimeError("unexpected crash"))
    crash_delivery_id = f"crash-{uuid.uuid4().hex}"

    # An unhandled crash inside a transaction rolls back the delivery insert too.
    with pytest.raises(RuntimeError, match="unexpected crash"):
        async with webhook_db_session.begin_nested():
            await process_github_webhook(
                webhook_db_session,
                crash_client,
                delivery_id=crash_delivery_id,
                event="installation_repositories",
                payload={"action": "added", "installation": {"id": gh_inst_id}},
            )

    missing_row = (
        await webhook_db_session.execute(
            select(WebhookDelivery).where(WebhookDelivery.delivery_id == crash_delivery_id),
        )
    ).scalar_one_or_none()
    assert missing_row is None

    # A GitHubClientError records status=failed and returns 502 from the endpoint.
    upstream_fail_client = MockWebhookGitHubClient(error=Upstream("GitHub 503", status_code=503))
    app = _build_webhook_app(tmp_path, webhook_db_session, upstream_fail_client)
    transport = httpx.ASGITransport(app=app)
    failed_delivery_id = f"failed-{uuid.uuid4().hex}"

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await _post_signed(
                client,
                event="installation_repositories",
                delivery_id=failed_delivery_id,
                payload={"action": "added", "installation": {"id": gh_inst_id}},
            )
            assert res.status_code == 502

        failed_row = (
            await webhook_db_session.execute(
                select(WebhookDelivery).where(WebhookDelivery.delivery_id == failed_delivery_id),
            )
        ).scalar_one()
        assert failed_row.status == WebhookDeliveryStatus.FAILED
        assert failed_row.error == "Upstream"
        assert failed_row.processed_at is not None
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()


@pytest.mark.asyncio
async def test_pull_request_webhooks_update_tracked_prs_and_ignore_untracked(
    tmp_path: Path,
    webhook_db_session: AsyncSession,
) -> None:
    from app.models import (
        AgentEvent,
        PullRequest,
        Task,
        TaskRun,
        TaskStatus,
        User,
    )

    user = User(email=f"pr-webhook-{uuid.uuid4().hex[:8]}@example.com")
    webhook_db_session.add(user)
    await webhook_db_session.flush()

    gh_inst_id = 778801
    inst = GitHubInstallation(
        installation_id=gh_inst_id,
        account_login="octo-pr-org",
        account_type="Organization",
        user_id=user.id,
    )
    webhook_db_session.add(inst)
    await webhook_db_session.flush()

    gh_repo_id = 556601
    repo = Repository(
        installation_id=inst.id,
        github_repo_id=gh_repo_id,
        owner="octo-pr-org",
        name="demo-repo",
        default_branch="main",
        is_active=True,
    )
    webhook_db_session.add(repo)
    await webhook_db_session.flush()

    task = Task(
        repository_id=repo.id,
        created_by=user.id,
        issue_number=14,
        issue_title="Webhook tracked PR",
        issue_url="https://github.com/octo-pr-org/demo-repo/issues/14",
        status=TaskStatus.COMPLETED,
        current_stage="pr_created",
        idempotency_key=f"idem-{uuid.uuid4().hex}",
    )
    webhook_db_session.add(task)
    await webhook_db_session.flush()

    run = TaskRun(task_id=task.id, status=TaskStatus.COMPLETED)
    webhook_db_session.add(run)
    await webhook_db_session.flush()

    pr = PullRequest(
        task_id=task.id,
        run_id=run.id,
        repository_id=repo.id,
        branch_name="agent/issue-14",
        base_sha="a" * 40,
        base_branch="main",
        commit_sha="b" * 40,
        tree_sha="c" * 40,
        pr_number=42,
        pr_node_id="PR_kwDO42",
        pr_url="https://github.com/octo-pr-org/demo-repo/pull/42",
        pr_state="draft",
        publish_state="PR_CREATED",
    )
    webhook_db_session.add(pr)
    await webhook_db_session.flush()

    mock_gh = MockWebhookGitHubClient()
    app = _build_webhook_app(tmp_path, webhook_db_session, mock_gh)
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Untracked PR number is ignored
            untracked_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-untracked-{uuid.uuid4().hex}",
                payload={
                    "action": "opened",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 999, "draft": False, "merged": False},
                },
            )
            assert untracked_res.status_code == 200
            assert untracked_res.json()["status"] == "ignored"

            # 2. Unsupported PR action (e.g. labeled) on tracked PR is ignored
            labeled_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-labeled-{uuid.uuid4().hex}",
                payload={
                    "action": "labeled",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": True, "merged": False},
                },
            )
            assert labeled_res.status_code == 200
            assert labeled_res.json()["status"] == "ignored"

            # 3. ready_for_review -> open
            ready_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-ready-{uuid.uuid4().hex}",
                payload={
                    "action": "ready_for_review",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": False, "merged": False},
                },
            )
            assert ready_res.status_code == 200
            assert ready_res.json()["status"] == "processed"
            await webhook_db_session.refresh(pr)
            assert pr.pr_state == "open"

            # 4. converted_to_draft -> draft
            draft_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-draft-{uuid.uuid4().hex}",
                payload={
                    "action": "converted_to_draft",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": True, "merged": False},
                },
            )
            assert draft_res.status_code == 200
            await webhook_db_session.refresh(pr)
            assert pr.pr_state == "draft"

            # 5. synchronize -> head_modified_externally = True
            sync_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-sync-{uuid.uuid4().hex}",
                payload={
                    "action": "synchronize",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": True, "merged": False},
                },
            )
            assert sync_res.status_code == 200
            await webhook_db_session.refresh(pr)
            assert pr.head_modified_externally is True

            # 6. closed (merged=False) -> closed, merged_at still None
            closed_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-closed-{uuid.uuid4().hex}",
                payload={
                    "action": "closed",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": True, "merged": False},
                },
            )
            assert closed_res.status_code == 200
            await webhook_db_session.refresh(pr)
            assert pr.pr_state == "closed"
            assert pr.merged_at is None

            # 7. reopened (draft=False) -> open
            reopen_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-reopen-{uuid.uuid4().hex}",
                payload={
                    "action": "reopened",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {"number": 42, "draft": False, "merged": False},
                },
            )
            assert reopen_res.status_code == 200
            await webhook_db_session.refresh(pr)
            assert pr.pr_state == "open"

            # 8. closed (merged=True) -> merged + merged_at set
            merged_res = await _post_signed(
                client,
                event="pull_request",
                delivery_id=f"pr-merged-{uuid.uuid4().hex}",
                payload={
                    "action": "closed",
                    "repository": {"id": gh_repo_id, "full_name": "octo-pr-org/demo-repo"},
                    "pull_request": {
                        "number": 42,
                        "draft": False,
                        "merged": True,
                        "merged_at": "2026-12-25T20:15:00Z",
                    },
                },
            )
            assert merged_res.status_code == 200
            await webhook_db_session.refresh(pr)
            assert pr.pr_state == "merged"
            assert pr.merged_at is not None
            assert pr.merged_at.year == 2026

        events = (
            (
                await webhook_db_session.execute(
                    select(AgentEvent).where(AgentEvent.run_id == run.id),
                )
            )
            .scalars()
            .all()
        )
        assert len(events) == 6
    finally:
        if app.state.github_client is not None:
            await app.state.github_client.aclose()
        await app.state.redis_client.aclose()
        await app.state.db_engine.dispose()
