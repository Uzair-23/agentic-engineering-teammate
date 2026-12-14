"""Framework-free read-only GitHub App and REST API client."""

from github_client.client import GitHubClient, GitHubClientConfig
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
    GitHubLabel,
    GitHubRepository,
    PaginatedIssues,
    PaginatedRepositories,
)

__all__ = [
    "GitHubClient",
    "GitHubClientConfig",
    "GitHubClientError",
    "GitHubInstallation",
    "GitHubIssue",
    "GitHubIssueComment",
    "GitHubLabel",
    "GitHubRepository",
    "IssueIsPullRequest",
    "NotFound",
    "PaginatedIssues",
    "PaginatedRepositories",
    "PermissionDenied",
    "RateLimited",
    "Unauthorized",
    "Upstream",
]
