from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from github_client import (
    Conflict,
    DraftPRUnsupported,
    GitHubClient,
    GitHubClientConfig,
    GitHubTreeEntry,
    NotFound,
    PermissionMissing,
    RateLimited,
    Upstream,
    Validation,
    WriteDisabledError,
)


def _generate_private_pem() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


@pytest.fixture()
def key_path(tmp_path: Path) -> Path:
    path = tmp_path / "test-app.pem"
    path.write_text(_generate_private_pem(), encoding="utf-8")
    return path


class FakeClock:
    def __init__(self, initial: float = 1_760_000_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


def _token_resp(clock: FakeClock, token: str, perms: dict[str, str]) -> httpx.Response:
    expires_at = datetime.fromtimestamp(clock.now, tz=UTC) + timedelta(minutes=60)
    return httpx.Response(
        201,
        json={
            "token": token,
            "expires_at": expires_at.isoformat(),
            "permissions": perms,
        },
    )


async def test_write_methods_refuse_when_kill_switch_off(
    key_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_WRITE_ENABLED", raising=False)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError(f"No HTTP calls expected when write disabled: {request.url}")

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(WriteDisabledError):
            await client.get_contents_write_token(77, repository="widget")
        with pytest.raises(WriteDisabledError):
            await client.get_pull_requests_write_token(77, repository="widget")
        with pytest.raises(WriteDisabledError):
            await client.get_scoped_installation_token(
                77, repository="widget", permissions={"contents": "write"}
            )
        with pytest.raises(WriteDisabledError):
            await client.create_blob(77, "acme", "widget", content_base64="aGVsbG8=")
        with pytest.raises(WriteDisabledError):
            await client.create_tree(
                77,
                "acme",
                "widget",
                base_tree_sha="a" * 40,
                entries=[GitHubTreeEntry(path="app.py", sha="b" * 40)],
            )
        with pytest.raises(WriteDisabledError):
            await client.create_commit(
                77,
                "acme",
                "widget",
                message="Fix #1",
                tree_sha="c" * 40,
                parent_sha="a" * 40,
            )
        with pytest.raises(WriteDisabledError):
            await client.create_ref(77, "acme", "widget", branch="agent/1", sha="d" * 40)
        with pytest.raises(WriteDisabledError):
            await client.create_draft_pull_request(
                77,
                "acme",
                "widget",
                title="Fix #1: test",
                body="Summary",
                head_branch="agent/1",
                base_branch="main",
            )

    assert calls == 0

    # Even if write_enabled=True in config, explicit env GITHUB_WRITE_ENABLED=false blocks writes.
    monkeypatch.setenv("GITHUB_WRITE_ENABLED", "false")
    cfg_override = GitHubClientConfig(app_id=42, private_key_path=key_path, write_enabled=True)
    async with GitHubClient(cfg_override, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(WriteDisabledError):
            await client.create_ref(77, "acme", "widget", branch="agent/1", sha="d" * 40)
    assert calls == 0


async def test_scoped_write_tokens_and_permission_not_granted(
    key_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_WRITE_ENABLED", "true")
    clock = FakeClock()
    seen_requests: list[dict[str, Any]] = []
    deny_prs = False

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/app/installations/77/access_tokens"
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append(body)
        if body["permissions"] == {"pull_requests": "write"} and deny_prs:
            return httpx.Response(
                422,
                json={"message": "Requested permissions were not granted by installation"},
            )
        if body["permissions"] == {"contents": "write"}:
            return _token_resp(clock, "ghs_contents_write_secret", {"contents": "write"})
        return _token_resp(clock, "ghs_prs_write_secret", {"pull_requests": "write"})

    config = GitHubClientConfig(app_id=42, private_key_path=key_path)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        tok1 = await client.get_contents_write_token(77, repository="widget")
        tok2 = await client.get_pull_requests_write_token(77, repository="widget")
        assert tok1 == "ghs_contents_write_secret"
        assert tok2 == "ghs_prs_write_secret"
        assert 77 not in client._token_cache

        deny_prs = True
        with pytest.raises(PermissionMissing) as exc_info:
            await client.get_pull_requests_write_token(77, repository="widget")
        assert exc_info.value.error_code == "GITHUB_PERMISSION_NOT_GRANTED"
        assert "pull_requests:write" in str(exc_info.value)
        assert "installation" in str(exc_info.value).lower()

    assert seen_requests[:2] == [
        {"repositories": ["widget"], "permissions": {"contents": "write"}},
        {"repositories": ["widget"], "permissions": {"pull_requests": "write"}},
    ]


async def test_git_data_api_helpers_and_no_forbidden_write_methods(
    key_path: Path,
) -> None:
    clock = FakeClock()
    base_sha = "1" * 40
    base_tree_sha = "2" * 40
    blob_sha = "3" * 40
    new_tree_sha = "4" * 40
    new_commit_sha = "5" * 40
    recorded_calls: list[tuple[str, str, dict[str, Any] | None, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded_calls.append((request.method, request.url.path, body, auth))

        if request.url.path == "/app/installations/77/access_tokens":
            perms = (body or {}).get("permissions", {})
            if perms == {"contents": "write"}:
                return _token_resp(clock, "ghs_write_tok", perms)
            return _token_resp(clock, "ghs_read_tok", perms)
        if (
            request.url.path == f"/repos/acme/widget/git/commits/{base_sha}"
            and request.method == "GET"
        ):
            return httpx.Response(
                200,
                json={
                    "sha": base_sha,
                    "tree": {"sha": base_tree_sha},
                    "parents": [{"sha": "0" * 40}],
                    "message": "base",
                },
            )
        if request.url.path == "/repos/acme/widget/git/blobs" and request.method == "POST":
            return httpx.Response(
                201, json={"sha": blob_sha, "url": "https://api.github.com/blobs/3"}
            )
        if request.url.path == "/repos/acme/widget/git/trees" and request.method == "POST":
            return httpx.Response(201, json={"sha": new_tree_sha})
        if request.url.path == "/repos/acme/widget/git/commits" and request.method == "POST":
            assert "author" not in (body or {})
            assert "committer" not in (body or {})
            return httpx.Response(
                201,
                json={
                    "sha": new_commit_sha,
                    "tree": {"sha": new_tree_sha},
                    "parents": [{"sha": base_sha}],
                    "message": (body or {}).get("message", ""),
                },
            )
        if (
            request.url.path == "/repos/acme/widget/git/ref/heads/agent/fix-1"
            and request.method == "GET"
        ):
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path == "/repos/acme/widget/git/refs" and request.method == "POST":
            if (body or {}).get("sha") == "9" * 40:
                return httpx.Response(422, json={"message": "Reference already exists"})
            return httpx.Response(
                201,
                json={
                    "ref": "refs/heads/agent/fix-1",
                    "object": {"sha": new_commit_sha, "type": "commit"},
                },
            )
        raise AssertionError(f"Unexpected call: {request.method} {request.url}")

    # Verify forbidden operations do not exist on GitHubClient at all.
    for forbidden in ("update_ref", "delete_ref", "force_push", "merge_pull_request", "merge"):
        assert not hasattr(GitHubClient, forbidden)

    config = GitHubClientConfig(app_id=42, private_key_path=key_path, write_enabled=True)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        base_commit = await client.get_commit(77, "acme", "widget", base_sha)
        assert base_commit.tree_sha == base_tree_sha

        write_tok = await client.get_contents_write_token(77, repository="widget")
        b64 = base64.b64encode(b"print('fixed')\n").decode("ascii")
        blob = await client.create_blob(77, "acme", "widget", content_base64=b64, token=write_tok)
        assert blob.sha == blob_sha

        tree = await client.create_tree(
            77,
            "acme",
            "widget",
            base_tree_sha=base_commit.tree_sha,
            entries=[GitHubTreeEntry(path="app/main.py", sha=blob.sha)],
            token=write_tok,
        )
        assert tree.sha == new_tree_sha

        commit = await client.create_commit(
            77,
            "acme",
            "widget",
            message="Fix #1: resolve edge case",
            tree_sha=tree.sha,
            parent_sha=base_sha,
            token=write_tok,
        )
        assert commit.sha == new_commit_sha
        assert commit.parents == [base_sha]

        assert await client.get_ref(77, "acme", "widget", "agent/fix-1") is None
        ref = await client.create_ref(
            77, "acme", "widget", branch="agent/fix-1", sha=commit.sha, token=write_tok
        )
        assert ref.ref == "refs/heads/agent/fix-1"
        assert ref.object_sha == new_commit_sha

        with pytest.raises(Conflict) as conflict_exc:
            await client.create_ref(
                77, "acme", "widget", branch="agent/fix-1", sha="9" * 40, token=write_tok
            )
        assert conflict_exc.value.error_code == "BRANCH_CONFLICT"

        with pytest.raises(ValueError):
            await client.create_blob(
                77, "acme", "widget", content_base64="not!base64", token=write_tok
            )
        with pytest.raises(ValueError):
            await client.create_tree(
                77,
                "acme",
                "widget",
                base_tree_sha=base_tree_sha,
                entries=[GitHubTreeEntry(path="../escape.py", sha=blob_sha)],
                token=write_tok,
            )


async def test_pull_request_helpers_draft_unsupported_and_compare(
    key_path: Path,
) -> None:
    clock = FakeClock()
    seen_pr_posts: list[dict[str, Any]] = []
    draft_unsupported = False

    def pr_json(*, number: int = 12, draft: bool = True, state: str = "open") -> dict[str, Any]:
        return {
            "id": 900 + number,
            "node_id": f"PR_node_{number}",
            "number": number,
            "state": state,
            "draft": draft,
            "merged": False,
            "title": "Fix #12: bug",
            "html_url": f"https://github.com/acme/widget/pull/{number}",
            "head": {"ref": "agent/fix-12", "sha": "5" * 40},
            "base": {"ref": "main", "sha": "1" * 40},
        }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/77/access_tokens":
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            perms = body.get("permissions", {})
            return _token_resp(clock, "ghs_pr_tok", perms)
        if request.url.path == "/repos/acme/widget/pulls" and request.method == "GET":
            assert request.url.params.get("head") == "acme:agent/fix-12"
            assert request.url.params.get("state") == "all"
            return httpx.Response(200, json=[pr_json(number=12, draft=True, state="open")])
        if request.url.path == "/repos/acme/widget/pulls" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            seen_pr_posts.append(body)
            assert body["draft"] is True
            if draft_unsupported:
                return httpx.Response(
                    422,
                    json={"message": "Draft pull requests are not supported on this plan"},
                )
            return httpx.Response(201, json=pr_json(number=13, draft=True, state="open"))
        if request.url.path == "/repos/acme/widget/pulls/13" and request.method == "GET":
            return httpx.Response(200, json=pr_json(number=13, draft=True, state="open"))
        if (
            request.url.path == f"/repos/acme/widget/compare/{'1' * 40}...main"
            and request.method == "GET"
        ):
            return httpx.Response(
                200,
                json={
                    "status": "behind",
                    "ahead_by": 0,
                    "behind_by": 3,
                    "total_commits": 3,
                    "files": [{"filename": f"src/f{i}.py"} for i in range(5)],
                },
            )
        raise AssertionError(f"Unexpected call: {request.method} {request.url}")

    config = GitHubClientConfig(app_id=42, private_key_path=key_path, write_enabled=True)
    async with GitHubClient(config, transport=httpx.MockTransport(handler), clock=clock) as client:
        existing = await client.list_pull_requests_by_head(
            77, "acme", "widget", head_branch="agent/fix-12", state="all"
        )
        assert len(existing) == 1
        assert existing[0].number == 12
        assert existing[0].draft is True

        created = await client.create_draft_pull_request(
            77,
            "acme",
            "widget",
            title="Fix #12: bug",
            body="## Summary\nFix",
            head_branch="agent/fix-12",
            base_branch="main",
        )
        assert created.number == 13
        assert created.node_id == "PR_node_13"
        assert created.draft is True

        fetched = await client.get_pull_request(77, "acme", "widget", 13)
        assert fetched.number == 13

        cmp_res = await client.compare_commits(
            77, "acme", "widget", base="1" * 40, head="main", max_files=2
        )
        assert cmp_res.status == "behind"
        assert cmp_res.ahead_by == 0
        assert cmp_res.behind_by == 3
        assert cmp_res.files == ["src/f0.py", "src/f1.py"]
        assert cmp_res.total_files == 5
        assert cmp_res.truncated is True

        # Draft refusal never falls back to a non-draft PR.
        draft_unsupported = True
        posts_before = len(seen_pr_posts)
        with pytest.raises(DraftPRUnsupported) as draft_exc:
            await client.create_draft_pull_request(
                77,
                "acme",
                "widget",
                title="Fix #12: bug",
                body="## Summary\nFix",
                head_branch="agent/fix-12",
                base_branch="main",
            )
        assert draft_exc.value.error_code == "DRAFT_PR_UNSUPPORTED"
        assert len(seen_pr_posts) == posts_before + 1
        assert all(p["draft"] is True for p in seen_pr_posts)


async def test_secondary_rate_limit_retries_honoring_retry_after_without_token_leak(
    key_path: Path,
) -> None:
    clock = FakeClock()
    sleeps: list[float] = []
    attempts = 0
    secret = "ghs_super_secret_write_token"

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if request.url.path == "/app/installations/77/access_tokens":
            return _token_resp(clock, secret, {"contents": "write"})
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                403,
                headers={"retry-after": "2"},
                json={"message": "You have exceeded a secondary rate limit"},
            )
        return httpx.Response(201, json={"sha": "3" * 40})

    config = GitHubClientConfig(
        app_id=42,
        private_key_path=key_path,
        write_enabled=True,
        max_retries=2,
        max_retry_after_seconds=10.0,
    )
    async with GitHubClient(
        config,
        transport=httpx.MockTransport(handler),
        clock=clock,
        sleep=fake_sleep,
    ) as client:
        blob = await client.create_blob(
            77,
            "acme",
            "widget",
            content_base64="aGVsbG8=",
            token=secret,
        )
        assert blob.sha == "3" * 40

    assert attempts == 2
    assert sleeps == [2.0]

    # Persistent secondary rate limit exhausts retries and raises RateLimited without leaking token.
    def always_limited(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"retry-after": "1"},
            json={"message": "You have exceeded a secondary rate limit"},
        )

    async with GitHubClient(
        config,
        transport=httpx.MockTransport(always_limited),
        clock=clock,
        sleep=fake_sleep,
    ) as client:
        with pytest.raises(RateLimited) as exc_info:
            await client.create_blob(
                77,
                "acme",
                "widget",
                content_base64="aGVsbG8=",
                token=secret,
            )
        assert secret not in str(exc_info.value)

    # Verify Validation, NotFound, and Upstream error types behave cleanly.
    def error_422(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "Invalid tree entry"})

    async with GitHubClient(
        config, transport=httpx.MockTransport(error_422), clock=clock
    ) as client:
        with pytest.raises(Validation):
            await client.create_blob(77, "acme", "widget", content_base64="aGVsbG8=", token=secret)

    def error_404(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    async with GitHubClient(
        config, transport=httpx.MockTransport(error_404), clock=clock
    ) as client:
        with pytest.raises(NotFound):
            await client.get_commit(77, "acme", "widget", "1" * 40, token=secret)

    def error_502(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, json={"message": "Bad Gateway"})

    async with GitHubClient(
        config,
        transport=httpx.MockTransport(error_502),
        clock=clock,
        sleep=fake_sleep,
    ) as client:
        with pytest.raises(Upstream):
            await client.get_commit(77, "acme", "widget", "1" * 40, token=secret)
