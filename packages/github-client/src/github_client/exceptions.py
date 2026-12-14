from __future__ import annotations

from datetime import datetime


class GitHubClientError(Exception):
    """Base exception for errors raised by the GitHub client package."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class Unauthorized(GitHubClientError):
    """Raised when GitHub rejects App JWT or installation token credentials (HTTP 401)."""


class PermissionDenied(GitHubClientError):
    """Raised when the GitHub App lacks permission for the requested resource (HTTP 403)."""


class NotFound(GitHubClientError):
    """Raised when the requested GitHub resource does not exist or is a pull request (HTTP 404)."""


class IssueIsPullRequest(NotFound):
    """Raised when an issue lookup resolves to a pull request instead of an issue."""


class RateLimited(GitHubClientError):
    """Raised when GitHub rate limits a request (HTTP 429 or rate-limit 403)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        reset_at: datetime | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after_seconds = retry_after_seconds
        self.reset_at = reset_at


class Upstream(GitHubClientError):
    """Raised on GitHub 5xx responses, request timeouts, transport errors, or invalid payloads."""
