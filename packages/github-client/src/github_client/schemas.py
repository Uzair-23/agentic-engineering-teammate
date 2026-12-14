from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class GitHubRepository(BaseModel):
    """Minimal placeholder schema for a GitHub repository."""

    model_config = ConfigDict(extra="ignore")

    id: int
    owner: str
    name: str
    full_name: str
    default_branch: str = "main"


class GitHubIssue(BaseModel):
    """Minimal placeholder schema for a GitHub issue."""

    model_config = ConfigDict(extra="ignore")

    number: int
    title: str
    body: str | None = None
