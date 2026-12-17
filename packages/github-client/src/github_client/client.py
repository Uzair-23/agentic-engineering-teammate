from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import jwt
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError

from github_client.exceptions import (
    GitHubClientError,
    IssueIsPullRequest,
    NotFound,
    PermissionDenied,
    RateLimited,
    Unauthorized,
    Upstream,
)
from github_client.schemas import (
    GitHubInstallation,
    GitHubIssue,
    GitHubIssueComment,
    GitHubRepository,
    PaginatedIssues,
    PaginatedRepositories,
)

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_NEXT_LINK_RE = re.compile(r'<[^>]+>\s*;\s*rel="next"')
_GITHUB_API_VERSION = "2022-11-28"
_USER_AGENT = "agentic-engineering-teammate-github-client/0.1.0"


def _validate_positive_int(value: int, name: str) -> int:
    if value < 1:
        raise ValueError(f"{name} must be >= 1")
    return value


def _validate_repo_segment(value: str, name: str) -> str:
    stripped = value.strip()
    if not stripped or stripped in {".", ".."} or not _SAFE_SEGMENT_RE.fullmatch(stripped):
        raise ValueError(f"{name} contains invalid characters")
    return stripped


def _has_next_link(link_header: str | None) -> bool:
    if not link_header:
        return False
    return bool(_NEXT_LINK_RE.search(link_header))


def _parse_retry_after(value: str | None, *, now_ts: float) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        parsed_dt = parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    return max(0.0, parsed_dt.timestamp() - now_ts)


def _parse_ratelimit_reset(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        epoch = int(value.strip())
    except ValueError:
        return None
    if epoch < 0:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC)


def _parse_ratelimit_remaining(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _is_rate_limit_message(response: httpx.Response) -> bool:
    try:
        payload = response.json()
    except ValueError:
        return False
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, str) and "rate limit" in message.lower():
            return True
    return False


@dataclass(slots=True)
class _CachedToken:
    token: str
    expires_at: datetime

    def __repr__(self) -> str:
        return f"_CachedToken(token='[REDACTED]', expires_at={self.expires_at.isoformat()!r})"


class GitHubClientConfig(BaseModel):
    """Configuration for constructing a read-only GitHub App client."""

    model_config = ConfigDict(frozen=True)

    app_id: int = Field(ge=1)
    private_key_path: Path
    api_base_url: AnyHttpUrl = AnyHttpUrl("https://api.github.com")
    timeout_seconds: float = Field(default=15.0, gt=0.0)
    max_retries: int = Field(default=2, ge=0, le=2)
    backoff_base_seconds: float = Field(default=0.25, ge=0.0)
    token_refresh_skew_seconds: int = Field(default=60, ge=0)
    jwt_ttl_seconds: int = Field(default=540, ge=60, le=540)


class GitHubClient:
    """Async read-only GitHub App and REST API client."""

    def __init__(
        self,
        config: GitHubClientConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self._clock: Callable[[], float] = clock or time.time
        self._sleep: Callable[[float], Awaitable[None]] = sleep or asyncio.sleep
        self._private_key_pem: str | None = None
        self._token_cache: dict[int, _CachedToken] = {}
        self._token_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            base_url=str(config.api_base_url).rstrip("/"),
            timeout=httpx.Timeout(config.timeout_seconds),
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": _GITHUB_API_VERSION,
                "User-Agent": _USER_AGENT,
            },
        )

    def __repr__(self) -> str:
        return (
            f"GitHubClient(app_id={self.config.app_id!r}, "
            f"api_base_url={str(self.config.api_base_url)!r})"
        )

    async def __aenter__(self) -> GitHubClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close underlying HTTP connections and clear in-memory token cache."""
        self._token_cache.clear()
        await self._http.aclose()

    def _load_private_key(self) -> str:
        if self._private_key_pem is not None:
            return self._private_key_pem
        try:
            key_text = self.config.private_key_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise GitHubClientError("Failed to read GitHub App private key file") from exc
        if not key_text.strip():
            raise GitHubClientError("GitHub App private key file is empty")
        self._private_key_pem = key_text
        return key_text

    def _build_app_jwt(self) -> str:
        now = int(self._clock())
        payload = {
            "iat": now - 60,
            "exp": now + self.config.jwt_ttl_seconds,
            "iss": str(self.config.app_id),
        }
        private_key = self._load_private_key()
        try:
            encoded = jwt.encode(payload, private_key, algorithm="RS256")
        except Exception as exc:
            raise GitHubClientError("Failed to sign GitHub App JWT") from exc
        return str(encoded)

    async def get_installation_token(self, installation_id: int) -> str:
        """Return a short-lived in-memory cached GitHub installation access token."""
        return await self._get_installation_token(installation_id)

    async def get_scoped_installation_token(
        self,
        installation_id: int,
        *,
        repository: str,
        permissions: dict[str, str] | None = None,
    ) -> str:
        """Mint a fresh short-lived installation token scoped to a single repository.

        Defaults to strictly read-only ``{"contents": "read"}`` and never shares the
        unscoped installation token cache.
        """
        _validate_positive_int(installation_id, "installation_id")
        safe_repo = _validate_repo_segment(repository, "repository")
        resolved_permissions = (
            dict(permissions) if permissions is not None else {"contents": "read"}
        )
        if not resolved_permissions or any(
            not isinstance(k, str) or not k or not isinstance(v, str) or not v
            for k, v in resolved_permissions.items()
        ):
            raise ValueError("permissions must be a non-empty mapping of permission scopes")

        response = await self._request_with_app_jwt(
            "POST",
            f"/app/installations/{installation_id}/access_tokens",
            json_body={
                "repositories": [safe_repo],
                "permissions": resolved_permissions,
            },
        )
        payload = self._decode_json_object(response)
        token = payload.get("token")
        expires_raw = payload.get("expires_at")
        if not isinstance(token, str) or not token:
            raise Upstream("GitHub installation token response missing token")
        if not isinstance(expires_raw, str):
            raise Upstream("GitHub installation token response missing expires_at")
        try:
            expires_at = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise Upstream("GitHub installation token response had invalid expires_at") from exc
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return token

    async def _get_installation_token(self, installation_id: int) -> str:
        _validate_positive_int(installation_id, "installation_id")
        now_dt = datetime.fromtimestamp(self._clock(), tz=UTC)
        skew = timedelta(seconds=self.config.token_refresh_skew_seconds)

        cached = self._token_cache.get(installation_id)
        if cached is not None and cached.expires_at > now_dt + skew:
            return cached.token

        async with self._token_lock:
            now_dt = datetime.fromtimestamp(self._clock(), tz=UTC)
            cached = self._token_cache.get(installation_id)
            if cached is not None and cached.expires_at > now_dt + skew:
                return cached.token

            response = await self._request_with_app_jwt(
                "POST",
                f"/app/installations/{installation_id}/access_tokens",
            )
            payload = self._decode_json_object(response)
            token = payload.get("token")
            expires_raw = payload.get("expires_at")
            if not isinstance(token, str) or not token:
                raise Upstream("GitHub installation token response missing token")
            if not isinstance(expires_raw, str):
                raise Upstream("GitHub installation token response missing expires_at")
            try:
                expires_at = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
            except ValueError as exc:
                raise Upstream("GitHub installation token response had invalid expires_at") from exc
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=UTC)

            self._token_cache[installation_id] = _CachedToken(
                token=token,
                expires_at=expires_at,
            )
            return token

    async def _request_with_app_jwt(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        app_jwt = self._build_app_jwt()
        return await self._send_with_retry(
            method,
            path,
            bearer_token=app_jwt,
            params=params,
            json_body=json_body,
        )

    async def _request_with_installation_token(
        self,
        installation_id: int,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        token = await self._get_installation_token(installation_id)
        return await self._send_with_retry(
            method,
            path,
            bearer_token=token,
            params=params,
            installation_id=installation_id,
        )

    async def _send_with_retry(
        self,
        method: str,
        path: str,
        *,
        bearer_token: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        installation_id: int | None = None,
    ) -> httpx.Response:
        max_attempts = 1 + self.config.max_retries
        headers = {"Authorization": f"Bearer {bearer_token}"}

        for attempt in range(max_attempts):
            try:
                response = await self._http.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                if attempt < max_attempts - 1:
                    await self._sleep(self._compute_backoff(attempt))
                    continue
                raise Upstream("GitHub API request timed out") from exc
            except httpx.RequestError as exc:
                # Never expose underlying httpx exception text that may echo request details.
                raise Upstream("GitHub API transport error") from exc

            if 200 <= response.status_code < 300:
                return response

            if 500 <= response.status_code < 600:
                if attempt < max_attempts - 1:
                    await self._sleep(self._compute_backoff(attempt))
                    continue
                raise Upstream(
                    f"GitHub API upstream error (HTTP {response.status_code})",
                    status_code=response.status_code,
                )

            self._raise_for_client_error(response, installation_id=installation_id)

        raise Upstream("GitHub API request failed after retries")

    def _compute_backoff(self, attempt: int) -> float:
        base = self.config.backoff_base_seconds * float(1 << attempt)
        jitter = random.uniform(0.0, base * 0.25) if base > 0 else 0.0
        return base + jitter

    def _raise_for_client_error(
        self,
        response: httpx.Response,
        *,
        installation_id: int | None,
    ) -> None:
        status = response.status_code
        now_ts = self._clock()
        retry_after = _parse_retry_after(response.headers.get("retry-after"), now_ts=now_ts)
        reset_at = _parse_ratelimit_reset(response.headers.get("x-ratelimit-reset"))
        remaining = _parse_ratelimit_remaining(response.headers.get("x-ratelimit-remaining"))

        if status == 401:
            if installation_id is not None:
                self._token_cache.pop(installation_id, None)
            raise Unauthorized("GitHub authentication was rejected", status_code=401)

        if status == 429 or (
            status == 403
            and (remaining == 0 or retry_after is not None or _is_rate_limit_message(response))
        ):
            raise RateLimited(
                f"GitHub API rate limit exceeded (HTTP {status})",
                status_code=status,
                retry_after_seconds=retry_after,
                reset_at=reset_at,
            )

        if status == 403:
            raise PermissionDenied(
                "GitHub App lacks permission for the requested resource",
                status_code=403,
            )

        if status == 404:
            raise NotFound(
                "Requested GitHub resource was not found",
                status_code=404,
            )

        raise GitHubClientError(
            f"GitHub API request failed with HTTP {status}",
            status_code=status,
        )

    @staticmethod
    def _decode_json_object(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise Upstream("GitHub API returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise Upstream("GitHub API returned unexpected payload shape")
        return data

    @staticmethod
    def _decode_json_list(response: httpx.Response) -> list[dict[str, Any]]:
        try:
            data = response.json()
        except ValueError as exc:
            raise Upstream("GitHub API returned invalid JSON") from exc
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise Upstream("GitHub API returned unexpected list payload shape")
        return data

    async def get_installation(self, installation_id: int) -> GitHubInstallation:
        """Fetch metadata for a GitHub App installation."""
        _validate_positive_int(installation_id, "installation_id")
        response = await self._request_with_app_jwt("GET", f"/app/installations/{installation_id}")
        payload = self._decode_json_object(response)
        try:
            return GitHubInstallation.model_validate(payload)
        except ValidationError as exc:
            raise Upstream("GitHub installation payload failed schema validation") from exc

    async def list_installation_repositories(
        self,
        installation_id: int,
        *,
        page: int = 1,
        per_page: int = 30,
    ) -> PaginatedRepositories:
        """List repositories accessible to an installation (one page)."""
        _validate_positive_int(installation_id, "installation_id")
        _validate_positive_int(page, "page")
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be between 1 and 100")

        response = await self._request_with_installation_token(
            installation_id,
            "GET",
            "/installation/repositories",
            params={"page": page, "per_page": per_page},
        )
        payload = self._decode_json_object(response)
        raw_repos = payload.get("repositories")
        total_count = payload.get("total_count")
        if not isinstance(raw_repos, list) or not isinstance(total_count, int):
            raise Upstream("GitHub installation repositories payload failed validation")

        try:
            items = [GitHubRepository.model_validate(item) for item in raw_repos]
        except ValidationError as exc:
            raise Upstream("GitHub repository item failed schema validation") from exc

        has_next = _has_next_link(response.headers.get("link")) or (page * per_page < total_count)
        return PaginatedRepositories(
            items=items,
            total_count=total_count,
            page=page,
            per_page=per_page,
            has_next=has_next,
        )

    async def get_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
    ) -> GitHubRepository:
        """Fetch repository metadata for a connected installation."""
        _validate_positive_int(installation_id, "installation_id")
        safe_owner = _validate_repo_segment(owner, "owner")
        safe_repo = _validate_repo_segment(repo, "repo")

        response = await self._request_with_installation_token(
            installation_id,
            "GET",
            f"/repos/{safe_owner}/{safe_repo}",
        )
        payload = self._decode_json_object(response)
        try:
            return GitHubRepository.model_validate(payload)
        except ValidationError as exc:
            raise Upstream("GitHub repository payload failed schema validation") from exc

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
        """List repository issues (excluding pull requests) for a single page."""
        _validate_positive_int(installation_id, "installation_id")
        safe_owner = _validate_repo_segment(owner, "owner")
        safe_repo = _validate_repo_segment(repo, "repo")
        _validate_positive_int(page, "page")
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be between 1 and 100")

        response = await self._request_with_installation_token(
            installation_id,
            "GET",
            f"/repos/{safe_owner}/{safe_repo}/issues",
            params={"state": state, "page": page, "per_page": per_page},
        )
        raw_items = self._decode_json_list(response)
        # GitHub's /issues endpoint includes pull requests with a `pull_request` key.
        issue_payloads = [item for item in raw_items if "pull_request" not in item]

        try:
            items = [GitHubIssue.model_validate(item) for item in issue_payloads]
        except ValidationError as exc:
            raise Upstream("GitHub issue item failed schema validation") from exc

        return PaginatedIssues(
            items=items,
            page=page,
            per_page=per_page,
            has_next=_has_next_link(response.headers.get("link")),
        )

    async def get_issue(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> GitHubIssue:
        """Fetch a single issue, rejecting pull requests."""
        _validate_positive_int(installation_id, "installation_id")
        safe_owner = _validate_repo_segment(owner, "owner")
        safe_repo = _validate_repo_segment(repo, "repo")
        _validate_positive_int(issue_number, "issue_number")

        response = await self._request_with_installation_token(
            installation_id,
            "GET",
            f"/repos/{safe_owner}/{safe_repo}/issues/{issue_number}",
        )
        payload = self._decode_json_object(response)
        if "pull_request" in payload:
            raise IssueIsPullRequest(
                f"GitHub item #{issue_number} is a pull request, not an issue",
                status_code=404,
            )
        try:
            return GitHubIssue.model_validate(payload)
        except ValidationError as exc:
            raise Upstream("GitHub issue payload failed schema validation") from exc

    async def list_issue_comments(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        issue_number: int,
        *,
        max_comments: int = 50,
    ) -> list[GitHubIssueComment]:
        """Fetch issue comments across pages up to `max_comments`."""
        _validate_positive_int(installation_id, "installation_id")
        safe_owner = _validate_repo_segment(owner, "owner")
        safe_repo = _validate_repo_segment(repo, "repo")
        _validate_positive_int(issue_number, "issue_number")
        _validate_positive_int(max_comments, "max_comments")

        comments: list[GitHubIssueComment] = []
        page = 1

        while len(comments) < max_comments:
            remaining_cap = max_comments - len(comments)
            per_page = min(100, remaining_cap)
            response = await self._request_with_installation_token(
                installation_id,
                "GET",
                f"/repos/{safe_owner}/{safe_repo}/issues/{issue_number}/comments",
                params={"page": page, "per_page": per_page},
            )
            raw_items = self._decode_json_list(response)
            if not raw_items:
                break

            try:
                page_comments = [GitHubIssueComment.model_validate(item) for item in raw_items]
            except ValidationError as exc:
                raise Upstream("GitHub issue comment failed schema validation") from exc

            comments.extend(page_comments[:remaining_cap])
            if len(comments) >= max_comments or not _has_next_link(response.headers.get("link")):
                break

            if _parse_ratelimit_remaining(response.headers.get("x-ratelimit-remaining")) == 0:
                raise RateLimited(
                    "GitHub API rate limit exhausted before fetching remaining comment pages",
                    status_code=429,
                    reset_at=_parse_ratelimit_reset(response.headers.get("x-ratelimit-reset")),
                )

            page += 1

        return comments
