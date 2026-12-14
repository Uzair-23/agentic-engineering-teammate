from __future__ import annotations

from pathlib import Path

from pydantic import AnyHttpUrl, BaseModel, ConfigDict


class GitHubClientConfig(BaseModel):
    """Configuration skeleton for constructing a GitHub client."""

    model_config = ConfigDict(frozen=True)

    app_id: int
    private_key_path: Path
    api_base_url: AnyHttpUrl = AnyHttpUrl("https://api.github.com")
    timeout_seconds: float = 15.0


class GitHubClient:
    """Skeleton client for GitHub App authentication and REST API calls."""

    def __init__(self, config: GitHubClientConfig) -> None:
        self.config = config
