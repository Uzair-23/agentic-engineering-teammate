from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from github_client import (
    GitHubClient,
    GitHubClientConfig,
    IssueIsPullRequest,
    NotFound,
    PermissionDenied,
    RateLimited,
    Unauthorized,
    Upstream,
)


def _generate_rsa_keypair() -> tuple[str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )
    return private_pem, public_pem


@pytest.fixture()
def rsa_keys(tmp_path: Path) -> tuple[Path, str, str]:
    private_pem, public_pem = _generate_rsa_keypair()
    key_path = tmp_path / "test-app.pem"
    key_path.write_text(private_pem, encoding="utf-8")
    return key_path, private_pem, public_pem


class FakeClock:
    def __init__(self, initial: float = 1_760_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


def _repo_payload(
    *,
    repo_id: int = 101,
    owner: str = "acme",
    name: str = "widget",
    size_kb: int = 512,
) -> dict[str, Any]:
    return {
        "id": repo_id,
        "name": name,
        "full_name": f"{owner}/{name}",
        "owner": {"login": owner},
        "private": True,
        "default_branch": "main",
        "language": "Python",
        "size": size_kb,
        "archived": False,
        "disabled": False,
        "extra_unused_field": "ignored",
    }


def _issue_payload(
    *,
    issue_id: int = 1001,
    number: int = 42,
    title: str = "Fix edge case",
    is_pr: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": issue_id,
        "number": number,
        "title": title,
        "body": "Steps to reproduce...",
        "state": "open",
        "labels": [{"name": "bug", "color": "d73a4a"}],
        "user": {"login": "octocat"},
        "comments": 2,
        "html_url": f"https://github.com/acme/widget/issues/{number}",
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-02T12:00:00Z",
    }
    if is_pr:
        data["pull_request"] = {"url": f"https://api.github.com/repos/acme/widget/pulls/{number}"}
    return data


async def test_app_jwt_claims_and_token_cache_lifecycle(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, private_pem, public_pem = rsa_keys
    clock = FakeClock()
    seen_jwts: list[str] = []
    token_exchanges = 0
    current_token = "ghs_first_secret_token"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_exchanges, current_token
        auth_header = request.headers["Authorization"]
        assert auth_header.startswith("Bearer ")
        bearer = auth_header.removeprefix("Bearer ")

        if request.url.path == "/app/installations/77/access_tokens":
            token_exchanges += 1
            seen_jwts.append(bearer)
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": current_token, "expires_at": expires_at.isoformat()},
            )

        if request.url.path == "/repos/acme/widget":
            assert bearer == current_token
            return httpx.Response(200, json=_repo_payload())

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    config = GitHubClientConfig(app_id=9876, private_key_path=key_path)
    async with GitHubClient(
        config,
        transport=httpx.MockTransport(handler),
        clock=clock,
    ) as client:
        # Secret values must never appear in repr(client).
        client_repr = repr(client)
        assert "ghs_" not in client_repr
        assert "BEGIN PRIVATE KEY" not in client_repr
        assert private_pem not in client_repr

        await client.get_repository(77, "acme", "widget")
        await client.get_repository(77, "acme", "widget")
        assert token_exchanges == 1

        # Verify JWT claims & RS256 signature.
        decoded = jwt.decode(
            seen_jwts[0],
            public_pem,
            algorithms=["RS256"],
            options={"verify_exp": False},
        )
        assert decoded["iss"] == "9876"
        assert decoded["iat"] == int(clock.now) - 60
        assert decoded["exp"] == int(clock.now) + 540
        assert decoded["exp"] - int(clock.now) <= 540

        # Advance clock into refresh skew window (59 minutes 30s elapsed; 30s left < 60s skew).
        clock.now += 59 * 60 + 30
        current_token = "ghs_refreshed_secret_token"
        await client.get_repository(77, "acme", "widget")
        assert token_exchanges == 2


async def test_concurrent_requests_exchange_token_once(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, _, _ = rsa_keys
    clock = FakeClock()
    token_exchanges = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_exchanges
        if request.url.path == "/app/installations/77/access_tokens":
            token_exchanges += 1
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": "ghs_concurrent_token", "expires_at": expires_at.isoformat()},
            )
        return httpx.Response(200, json=_repo_payload())

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        results = await asyncio.gather(
            client.get_repository(77, "acme", "widget"),
            client.get_repository(77, "acme", "widget"),
            client.get_repository(77, "acme", "widget"),
        )

    assert len(results) == 3
    assert token_exchanges == 1


async def test_read_only_methods_and_pr_exclusion(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, _, _ = rsa_keys
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/77":
            return httpx.Response(
                200,
                json={
                    "id": 77,
                    "account": {"login": "acme", "type": "Organization"},
                    "permissions": {"issues": "read", "contents": "read"},
                    "repository_selection": "selected",
                    "suspended_at": None,
                },
            )
        if request.url.path == "/app/installations/77/access_tokens":
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": "ghs_test_token", "expires_at": expires_at.isoformat()},
            )
        if request.url.path == "/installation/repositories":
            assert request.url.params["page"] == "1"
            assert request.url.params["per_page"] == "2"
            return httpx.Response(
                200,
                headers={
                    "Link": (
                        '<https://api.github.com/installation/repositories?page=2>; rel="next"'
                    )
                },
                json={
                    "total_count": 3,
                    "repositories": [
                        _repo_payload(repo_id=1, name="alpha"),
                        _repo_payload(repo_id=2, name="beta"),
                    ],
                },
            )
        if request.url.path == "/repos/acme/alpha/issues":
            assert request.url.params["state"] == "closed"
            return httpx.Response(
                200,
                json=[
                    _issue_payload(issue_id=1, number=10, title="Real bug", is_pr=False),
                    _issue_payload(issue_id=2, number=11, title="PR item", is_pr=True),
                ],
            )
        if request.url.path == "/repos/acme/alpha/issues/10":
            return httpx.Response(200, json=_issue_payload(issue_id=1, number=10, is_pr=False))
        if request.url.path == "/repos/acme/alpha/issues/11":
            return httpx.Response(200, json=_issue_payload(issue_id=2, number=11, is_pr=True))
        if request.url.path == "/repos/acme/alpha/issues/10/comments":
            page = request.url.params["page"]
            if page == "1":
                return httpx.Response(
                    200,
                    headers={
                        "Link": (
                            "<https://api.github.com/repos/acme/alpha/issues/10/comments?page=2>; "
                            'rel="next"'
                        )
                    },
                    json=[
                        {
                            "id": 1,
                            "body": "First",
                            "user": {"login": "alice"},
                            "created_at": "2026-12-01T10:00:00Z",
                            "updated_at": "2026-12-01T10:00:00Z",
                        },
                        {
                            "id": 2,
                            "body": "Second",
                            "user": None,
                            "created_at": "2026-12-01T11:00:00Z",
                            "updated_at": "2026-12-01T11:00:00Z",
                        },
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 3,
                        "body": "Third",
                        "user": {"login": "bob"},
                        "created_at": "2026-12-01T12:00:00Z",
                        "updated_at": "2026-12-01T12:00:00Z",
                    },
                    {
                        "id": 4,
                        "body": "Fourth (should be capped)",
                        "user": {"login": "carol"},
                        "created_at": "2026-12-01T13:00:00Z",
                        "updated_at": "2026-12-01T13:00:00Z",
                    },
                ],
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        installation = await client.get_installation(77)
        assert installation.id == 77
        assert installation.account_login == "acme"
        assert installation.account_type == "Organization"

        repos = await client.list_installation_repositories(77, page=1, per_page=2)
        assert repos.total_count == 3
        assert repos.has_next is True
        assert [r.name for r in repos.items] == ["alpha", "beta"]
        assert repos.items[0].owner == "acme"
        assert repos.items[0].size_kb == 512

        issues = await client.list_issues(77, "acme", "alpha", state="closed")
        assert [i.number for i in issues.items] == [10]
        assert issues.items[0].author_login == "octocat"
        assert issues.items[0].comments_count == 2

        issue = await client.get_issue(77, "acme", "alpha", 10)
        assert issue.number == 10

        with pytest.raises(IssueIsPullRequest):
            await client.get_issue(77, "acme", "alpha", 11)

        comments = await client.list_issue_comments(77, "acme", "alpha", 10, max_comments=3)
        assert [c.id for c in comments] == [1, 2, 3]
        assert comments[0].author_login == "alice"
        assert comments[1].author_login is None


@pytest.mark.parametrize(
    ("status_code", "headers", "body", "expected_exc"),
    [
        (401, {}, {"message": "Bad credentials"}, Unauthorized),
        (403, {}, {"message": "Resource not accessible by integration"}, PermissionDenied),
        (
            403,
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1760003600"},
            {"message": "API rate limit exceeded"},
            RateLimited,
        ),
        (
            429,
            {"retry-after": "30", "x-ratelimit-reset": "1760003600"},
            {"message": "Too many requests"},
            RateLimited,
        ),
        (404, {}, {"message": "Not Found"}, NotFound),
    ],
)
async def test_client_error_mapping_never_retries_or_leaks_tokens(
    rsa_keys: tuple[Path, str, str],
    status_code: int,
    headers: dict[str, str],
    body: dict[str, Any],
    expected_exc: type[Exception],
) -> None:
    key_path, private_pem, _ = rsa_keys
    clock = FakeClock()
    api_calls = 0
    sleeps: list[float] = []
    secret_token = "ghs_never_leak_this_token"

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal api_calls
        if request.url.path == "/app/installations/77/access_tokens":
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": secret_token, "expires_at": expires_at.isoformat()},
            )
        api_calls += 1
        return httpx.Response(status_code, headers=headers, json=body)

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(
        config,
        transport=httpx.MockTransport(handler),
        clock=clock,
        sleep=fake_sleep,
    ) as client:
        with pytest.raises(expected_exc) as exc_info:
            await client.get_repository(77, "acme", "widget")

    assert api_calls == 1
    assert sleeps == []
    assert secret_token not in str(exc_info.value)
    assert private_pem not in str(exc_info.value)

    if isinstance(exc_info.value, RateLimited):
        assert exc_info.value.reset_at == datetime.fromtimestamp(1_760_003_600, tz=UTC)
        if status_code == 429:
            assert exc_info.value.retry_after_seconds == 30.0


async def test_retries_at_most_twice_on_5xx_and_timeouts(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, _, _ = rsa_keys
    clock = FakeClock()
    sleeps: list[float] = []
    seen_timeouts: list[dict[str, float] | None] = []
    attempts = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler_5xx_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        seen_timeouts.append(request.extensions.get("timeout"))
        if request.url.path == "/app/installations/77/access_tokens":
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": "ghs_retry_token", "expires_at": expires_at.isoformat()},
            )
        attempts += 1
        if attempts < 3:
            return httpx.Response(503, json={"message": "Service Unavailable"})
        return httpx.Response(200, json=_repo_payload())

    config = GitHubClientConfig(
        app_id=42,
        private_key_path=key_path,
        timeout_seconds=12.5,
        backoff_base_seconds=0.1,
    )
    async with GitHubClient(
        config,
        transport=httpx.MockTransport(handler_5xx_then_ok),
        clock=clock,
        sleep=fake_sleep,
    ) as client:
        repo = await client.get_repository(77, "acme", "widget")

    assert repo.full_name == "acme/widget"
    assert attempts == 3
    assert len(sleeps) == 2
    assert all(t is not None and t.get("read") == 12.5 for t in seen_timeouts)

    # Persistent timeouts exhaust after 3 attempts (initial + 2 retries) and raise Upstream.
    timeout_attempts = 0
    timeout_sleeps: list[float] = []

    async def fake_sleep_timeout(delay: float) -> None:
        timeout_sleeps.append(delay)

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        nonlocal timeout_attempts
        if request.url.path == "/app/installations/77/access_tokens":
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": "ghs_timeout_token", "expires_at": expires_at.isoformat()},
            )
        timeout_attempts += 1
        raise httpx.ReadTimeout("timed out", request=request)

    async with GitHubClient(
        config,
        transport=httpx.MockTransport(handler_timeout),
        clock=clock,
        sleep=fake_sleep_timeout,
    ) as client:
        with pytest.raises(Upstream):
            await client.get_repository(77, "acme", "widget")

    assert timeout_attempts == 3
    assert len(timeout_sleeps) == 2


async def test_rejects_path_traversal_segments_and_exhausted_comment_ratelimit(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, _, _ = rsa_keys
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/77/access_tokens":
            expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
            return httpx.Response(
                201,
                json={"token": "ghs_token", "expires_at": expires_at.isoformat()},
            )
        if request.url.path == "/repos/acme/alpha/issues/10/comments":
            return httpx.Response(
                200,
                headers={
                    "Link": (
                        "<https://api.github.com/repos/acme/alpha/issues/10/comments?page=2>; "
                        'rel="next"'
                    ),
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": "1760003600",
                },
                json=[
                    {
                        "id": 1,
                        "body": json.dumps({"note": "first"}),
                        "user": {"login": "alice"},
                        "created_at": "2026-12-01T10:00:00Z",
                        "updated_at": "2026-12-01T10:00:00Z",
                    }
                ],
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        with pytest.raises(ValueError):
            await client.get_repository(77, "../other", "widget")

        with pytest.raises(RateLimited) as exc_info:
            await client.list_issue_comments(77, "acme", "alpha", 10, max_comments=10)
        assert exc_info.value.reset_at == datetime.fromtimestamp(1_760_003_600, tz=UTC)


async def test_scoped_installation_token_requests_single_repo_contents_read(
    rsa_keys: tuple[Path, str, str],
) -> None:
    key_path, _, _ = rsa_keys
    clock = FakeClock()
    recorded_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app/installations/77/access_tokens"
        assert request.method == "POST"
        body = json.loads(request.content.decode("utf-8"))
        recorded_bodies.append(body)
        expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
        return httpx.Response(
            201,
            json={
                "token": "ghs_scoped_read_only_token",
                "expires_at": expires_at.isoformat(),
                "permissions": {"contents": "read"},
            },
        )

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        token = await client.get_scoped_installation_token(77, repository="widget")
        assert token == "ghs_scoped_read_only_token"
        assert recorded_bodies == [
            {"repositories": ["widget"], "permissions": {"contents": "read"}}
        ]
        # Must not populate the unscoped installation token cache
        assert 77 not in client._token_cache

        with pytest.raises(ValueError):
            await client.get_scoped_installation_token(77, repository="../widget")
        with pytest.raises(ValueError):
            await client.get_scoped_installation_token(77, repository="widget", permissions={})
