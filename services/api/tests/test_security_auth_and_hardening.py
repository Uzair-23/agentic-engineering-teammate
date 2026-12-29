from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import PostgresDsn, RedisDsn, SecretStr, ValidationError

from app.api.deps import get_redis_client, get_task_enqueuer
from app.core.config import Settings
from app.core.rate_limit import resolve_client_ip
from app.db.session import get_db_session
from app.main import create_app
from app.models import AuditLog, GitHubInstallation, Repository, Task, User, UserSession


class _MemRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.counters: dict[str, int] = {}

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        _ = ex
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0

    async def incr(self, key: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def expire(self, _key: str, _seconds: int) -> bool:
        return True

    async def ttl(self, _key: str) -> int:
        return 42

    async def aclose(self) -> None:
        return None


class _FakeEnqueuer:
    async def enqueue_investigation(self, task_id: uuid.UUID, run_id: uuid.UUID) -> str:
        _ = task_id
        return f"run:{run_id}"

    async def enqueue_resume(self, run_id: uuid.UUID, approval_id: uuid.UUID) -> str:
        _ = run_id
        return f"resume:{approval_id}"


class _Result:
    def __init__(self, value: Any = None, rows: list[Any] | None = None) -> None:
        self._value = value
        self._rows = rows or []

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value

    def first(self) -> Any:
        return self._value

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)


class _SecurityStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.sessions: dict[uuid.UUID, UserSession] = {}
        self.installations: dict[uuid.UUID, GitHubInstallation] = {}
        self.repositories: dict[uuid.UUID, Repository] = {}
        self.tasks: dict[uuid.UUID, Task] = {}
        self.audit_logs: list[AuditLog] = []


class _SecuritySession:
    def __init__(self, store: _SecurityStore) -> None:
        self.store = store
        self.bind = None

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None and not isinstance(obj, AuditLog):
            obj.id = uuid.uuid4()
        now = datetime.now(UTC)
        if getattr(obj, "created_at", None) is None:
            obj.created_at = now
        if hasattr(obj, "updated_at") and getattr(obj, "updated_at", None) is None:
            obj.updated_at = now
        if isinstance(obj, User):
            self.store.users[obj.id] = obj
        elif isinstance(obj, UserSession):
            self.store.sessions[obj.id] = obj
        elif isinstance(obj, AuditLog):
            obj.id = len(self.store.audit_logs) + 1
            self.store.audit_logs.append(obj)
        elif isinstance(obj, Task):
            self.store.tasks[obj.id] = obj

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    async def execute(self, stmt: Any, _params: Any = None) -> _Result:
        sql_text = str(stmt)
        if sql_text.lstrip().upper().startswith("UPDATE USER_SESSIONS"):
            params = stmt.compile().params
            now = datetime.now(UTC)
            token_hash = params.get("token_hash_1")
            user_id = params.get("user_id_1")
            for sess in self.store.sessions.values():
                if sess.revoked_at is not None:
                    continue
                if token_hash is not None and sess.token_hash != token_hash:
                    continue
                if user_id is not None and sess.user_id != user_id:
                    continue
                sess.revoked_at = now
            return _Result()
        if "FROM user_sessions" in sql_text:
            params = stmt.compile().params
            token_hash = next(iter(params.values()), None)
            for sess in self.store.sessions.values():
                if sess.token_hash == token_hash:
                    return _Result(value=sess)
            return _Result(value=None)
        if "FROM users" in sql_text:
            params = stmt.compile().params
            val = next(iter(params.values()), None)
            for user in self.store.users.values():
                if user.id == val or user.email == val or user.github_user_id == val:
                    return _Result(value=user)
            return _Result(value=None)
        if "FROM repositories" in sql_text:
            params = stmt.compile().params
            vals = set(params.values())
            for repo in self.store.repositories.values():
                inst = self.store.installations.get(repo.installation_id)
                if inst is not None and repo.id in vals and inst.user_id in vals:
                    return _Result(value=(repo, inst))
            return _Result(value=None)
        if "count(tasks.id)" in sql_text.lower():
            return _Result(value=0)
        if "FROM tasks" in sql_text:
            params = stmt.compile().params
            vals = set(params.values())
            if "idempotency_key" in sql_text:
                return _Result(value=None)
            for task in self.store.tasks.values():
                if task.id in vals and task.created_by in vals:
                    return _Result(value=task)
            return _Result(value=None)
        return _Result(value=None)


def _base_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENVIRONMENT": "staging",
        "LOG_LEVEL": "INFO",
        "DATABASE_URL": PostgresDsn("postgresql+asyncpg://postgres:postgres@localhost:5432/test"),
        "REDIS_URL": RedisDsn("redis://localhost:6379/0"),
        "CORS_ORIGINS": ["https://app.example.com"],
        "WEB_BASE_URL": "https://app.example.com",
        "DEV_USER_EMAIL": "dev@example.com",
        "AUTH_MODE": "github",
        "GITHUB_APP_CLIENT_ID": "Iv1.testclient",
        "GITHUB_APP_CLIENT_SECRET": SecretStr("client-secret-123456"),
        "ALLOWED_GITHUB_LOGINS": ["alice"],
        "GITHUB_INTEGRATION_ENABLED": False,
        "RATE_LIMIT_ENABLED": False,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _build_test_client(
    store: _SecurityStore,
    settings: Settings,
    redis: _MemRedis | None = None,
) -> tuple[httpx.AsyncClient, _MemRedis]:
    app = create_app(settings=settings)
    resolved_redis = redis or _MemRedis()

    async def _db_override() -> AsyncIterator[_SecuritySession]:
        yield _SecuritySession(store)

    async def _redis_override() -> _MemRedis:
        return resolved_redis

    app.state.redis_client = resolved_redis
    app.dependency_overrides[get_db_session] = _db_override
    app.dependency_overrides[get_redis_client] = _redis_override
    app.dependency_overrides[get_task_enqueuer] = lambda: _FakeEnqueuer()
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://api.example.com",
    ), resolved_redis


def test_config_refuses_dev_auth_outside_dev_and_eval_token_in_production() -> None:
    with pytest.raises(ValidationError, match="dev auth mode is forbidden"):
        _base_settings(ENVIRONMENT="production", AUTH_MODE="dev")

    with pytest.raises(ValidationError, match="dev auth mode is forbidden"):
        _base_settings(ENVIRONMENT="staging", AUTH_MODE="dev")

    with pytest.raises(ValidationError, match="EVAL_SERVICE_TOKEN"):
        _base_settings(
            ENVIRONMENT="production",
            AUTH_MODE="github",
            EVAL_SERVICE_TOKEN=SecretStr("eval-secret"),
        )


@pytest.mark.asyncio
async def test_docs_disabled_outside_dev_and_body_size_limit_and_trusted_proxy() -> None:
    store = _SecurityStore()
    settings = _base_settings(ENVIRONMENT="production", MAX_REQUEST_BODY_BYTES=1024)
    client, _ = _build_test_client(store, settings)
    async with client:
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/redoc")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404

        oversized = await client.post(
            "/api/v1/tasks",
            headers={"Content-Length": "2048"},
            content=b"x" * 2048,
        )
        assert oversized.status_code == 413

    # Trusted proxy IP resolution
    class _Client:
        def __init__(self, host: str) -> None:
            self.host = host

    class _Req:
        def __init__(self, host: str, xff: str) -> None:
            self.client = _Client(host)
            self.headers = {"x-forwarded-for": xff}

    req_proxied: Any = _Req("127.0.0.1", "203.0.113.9, 10.0.0.1")
    req_direct: Any = _Req("198.51.100.7", "203.0.113.9")
    assert resolve_client_ip(req_proxied, ["127.0.0.1"]) == "203.0.113.9"
    assert resolve_client_ip(req_direct, ["127.0.0.1"]) == "198.51.100.7"


@pytest.mark.asyncio
async def test_github_pkce_login_allowlist_session_rotation_expiry_csrf_and_logout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _SecurityStore()
    settings = _base_settings(
        ALLOWED_GITHUB_LOGINS=["alice"],
        COOKIE_SECURE=True,
    )
    client, _ = _build_test_client(store, settings)

    async with client:
        # 1. Start login -> PKCE S256 + state
        login_resp = await client.get("/api/v1/auth/github/login", follow_redirects=False)
        assert login_resp.status_code == 302
        location = login_resp.headers["location"]
        parsed = urlparse(location)
        qs = parse_qs(parsed.query)
        assert qs["code_challenge_method"] == ["S256"]
        assert "code_challenge" in qs
        state = qs["state"][0]

        # 2. Denied for non-invited GitHub login
        async def _deny_identity(**_kwargs: Any) -> tuple[int, str, str, list[int]]:
            return (999, "mallory", "mallory@example.com", [10])

        monkeypatch.setattr(
            "app.api.v1.auth._fetch_github_user_identity_and_installations",
            _deny_identity,
        )
        denied_resp = await client.get(
            f"/api/v1/auth/github/callback?code=c1&state={state}",
            follow_redirects=False,
        )
        assert denied_resp.status_code == 302
        assert denied_resp.headers["location"] == "https://app.example.com/not-invited"
        assert "__Host-session" not in denied_resp.cookies
        assert any(a.action == "auth_login" and a.result == "denied" for a in store.audit_logs)

        # 3. Invited login succeeds with __Host-session + __Host-csrf
        login_resp2 = await client.get("/api/v1/auth/github/login", follow_redirects=False)
        state2 = parse_qs(urlparse(login_resp2.headers["location"]).query)["state"][0]

        async def _allow_identity(**_kwargs: Any) -> tuple[int, str, str, list[int]]:
            return (101, "alice", "alice@example.com", [555])

        monkeypatch.setattr(
            "app.api.v1.auth._fetch_github_user_identity_and_installations",
            _allow_identity,
        )
        ok_resp = await client.get(
            f"/api/v1/auth/github/callback?code=c2&state={state2}",
            follow_redirects=False,
        )
        assert ok_resp.status_code == 302
        assert ok_resp.headers["location"] == "https://app.example.com/"
        sess_cookie = ok_resp.cookies["__Host-session"]
        csrf_cookie = ok_resp.cookies["__Host-csrf"]
        assert any(a.action == "auth_login" and a.result == "success" for a in store.audit_logs)

        # 4. Authenticated GET /api/v1/me succeeds
        me_resp = await client.get("/api/v1/me", cookies={"__Host-session": sess_cookie})
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == "alice@example.com"

        # 5. CSRF failures: missing Origin or missing/mismatched X-CSRF-Token
        bad_origin = await client.post(
            "/api/v1/auth/logout",
            cookies={"__Host-session": sess_cookie, "__Host-csrf": csrf_cookie},
            headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf_cookie},
        )
        assert bad_origin.status_code == 403
        assert bad_origin.json()["detail"]["code"] == "csrf_origin_mismatch"

        bad_csrf = await client.post(
            "/api/v1/auth/logout",
            cookies={"__Host-session": sess_cookie, "__Host-csrf": csrf_cookie},
            headers={"Origin": "https://app.example.com", "X-CSRF-Token": "wrong"},
        )
        assert bad_csrf.status_code == 403
        assert bad_csrf.json()["detail"]["code"] == "csrf_token_mismatch"

        # 6. Logout revokes session -> subsequent /me is 401
        logout_resp = await client.post(
            "/api/v1/auth/logout",
            cookies={"__Host-session": sess_cookie, "__Host-csrf": csrf_cookie},
            headers={"Origin": "https://app.example.com", "X-CSRF-Token": csrf_cookie},
        )
        assert logout_resp.status_code == 200
        after_logout = await client.get("/api/v1/me", cookies={"__Host-session": sess_cookie})
        assert after_logout.status_code == 401

        # 7. Expired session returns 401
        user = next(iter(store.users.values()))
        expired_tok = "expired-token-value"
        store.sessions[uuid.uuid4()] = UserSession(
            id=uuid.uuid4(),
            token_hash=hashlib.sha256(expired_tok.encode()).hexdigest(),
            user_id=user.id,
            csrf_token_hash=hashlib.sha256(b"c").hexdigest(),
            last_seen_at=datetime.now(UTC) - timedelta(hours=2),
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        client.cookies.clear()
        client.cookies.set("__Host-session", expired_tok)
        exp_resp = await client.get("/api/v1/me")
        assert exp_resp.status_code == 401
        assert exp_resp.json()["detail"]["code"] == "session_expired"


@pytest.mark.asyncio
async def test_eval_service_account_repo_scope_and_cross_user_404_and_rate_limit() -> None:
    store = _SecurityStore()
    now = datetime.now(UTC)
    owner_user = User(id=uuid.uuid4(), email="owner@example.com", created_at=now, updated_at=now)
    eval_user = User(
        id=uuid.uuid4(), email="eval-service@local.invalid", created_at=now, updated_at=now
    )
    store.users[owner_user.id] = owner_user
    store.users[eval_user.id] = eval_user

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=eval_user.id,
        installation_id=77,
        account_login="eval-org",
        account_type="Organization",
        created_at=now,
        updated_at=now,
    )
    store.installations[inst.id] = inst
    allowed_repo = Repository(
        id=uuid.uuid4(),
        installation_id=inst.id,
        github_repo_id=1001,
        owner="eval-org",
        name="agentic-eval-1",
        default_branch="main",
        language="Python",
        is_private=True,
        size_kb=50,
        archived=False,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    forbidden_repo = Repository(
        id=uuid.uuid4(),
        installation_id=inst.id,
        github_repo_id=1002,
        owner="eval-org",
        name="prod-secret-repo",
        default_branch="main",
        language="Python",
        is_private=True,
        size_kb=50,
        archived=False,
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    store.repositories[allowed_repo.id] = allowed_repo
    store.repositories[forbidden_repo.id] = forbidden_repo

    other_task = Task(
        id=uuid.uuid4(),
        repository_id=allowed_repo.id,
        issue_number=1,
        status="QUEUED",
        current_stage="queued",
        created_by=owner_user.id,
        idempotency_key="other-1",
        created_at=now,
        updated_at=now,
    )
    store.tasks[other_task.id] = other_task

    settings = _base_settings(
        ENVIRONMENT="staging",
        EVAL_SERVICE_TOKEN=SecretStr("eval-bearer-secret"),
        EVAL_ALLOWED_REPOS=["eval-org/agentic-eval-1"],
        RATE_LIMIT_ENABLED=True,
        RATE_LIMIT_TASK_CREATE_PER_MINUTE=2,
        RATE_LIMIT_GENERAL_PER_MINUTE=10,
    )
    client, _ = _build_test_client(store, settings)
    async with client:
        # Cross-user task access returns 404
        cross = await client.get(
            f"/api/v1/tasks/{other_task.id}",
            headers={"Authorization": "Bearer eval-bearer-secret"},
        )
        assert cross.status_code == 404

        # Non-eval repo returns 404 for eval service account
        disallowed = await client.post(
            "/api/v1/tasks",
            headers={
                "Authorization": "Bearer eval-bearer-secret",
                "Idempotency-Key": "eval-disallowed",
            },
            json={"repository_id": str(forbidden_repo.id), "issue_number": 1},
        )
        assert disallowed.status_code == 404

        # Allowed eval repo succeeds and writes audit_log
        ok = await client.post(
            "/api/v1/tasks",
            headers={
                "Authorization": "Bearer eval-bearer-secret",
                "Idempotency-Key": "eval-ok-1",
            },
            json={"repository_id": str(allowed_repo.id), "issue_number": 2},
        )
        assert ok.status_code == 201
        assert any(
            a.action == "task_create" and a.actor_type == "eval_service" for a in store.audit_logs
        )

        # Second task create hits rate limit (1/min) with Retry-After
        limited = await client.post(
            "/api/v1/tasks",
            headers={
                "Authorization": "Bearer eval-bearer-secret",
                "Idempotency-Key": "eval-ok-2",
            },
            json={"repository_id": str(allowed_repo.id), "issue_number": 3},
        )
        assert limited.status_code == 429
        assert "retry-after" in limited.headers
