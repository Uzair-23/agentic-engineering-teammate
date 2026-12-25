from __future__ import annotations

from datetime import datetime


class GitHubClientError(Exception):
    """Base exception for errors raised by the GitHub client package."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class Unauthorized(GitHubClientError):
    """Raised when GitHub rejects App JWT or installation token credentials (HTTP 401)."""


class PermissionDenied(GitHubClientError):
    """Raised when the GitHub App lacks permission for the requested resource (HTTP 403)."""


class PermissionMissing(PermissionDenied):
    """Raised when the installation has not granted required permissions (e.g. write scope)."""


class WriteDisabledError(PermissionDenied):
    """Raised when a GitHub write operation is attempted while GITHUB_WRITE_ENABLED is false."""


class NotFound(GitHubClientError):
    """Raised when the requested GitHub resource does not exist or is a pull request (HTTP 404)."""


class IssueIsPullRequest(NotFound):
    """Raised when an issue lookup resolves to a pull request instead of an issue."""


class Conflict(GitHubClientError):
    """Raised when GitHub resource creation conflicts with existing state (e.g. ref exists)."""


class Validation(GitHubClientError):
    """Raised when GitHub rejects a request payload as invalid (HTTP 422)."""


class DraftPRUnsupported(Validation):
    """Raised when GitHub refuses to create a draft pull request for the repository/plan."""


class RateLimited(GitHubClientError):
    """Raised when GitHub rate limits a request (HTTP 429 or rate-limit 403)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
        reset_at: datetime | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, error_code=error_code)
        self.retry_after_seconds = retry_after_seconds
        self.reset_at = reset_at


class Upstream(GitHubClientError):
    """Raised on GitHub 5xx responses, request timeouts, transport errors, or invalid payloads."""
