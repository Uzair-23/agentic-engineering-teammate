"""Framework-free GitHub App and REST API client skeleton."""

from github_client.client import GitHubClient, GitHubClientConfig
from github_client.exceptions import GitHubClientError
from github_client.schemas import GitHubIssue, GitHubRepository

__all__ = [
    "GitHubClient",
    "GitHubClientConfig",
    "GitHubClientError",
    "GitHubIssue",
    "GitHubRepository",
]
