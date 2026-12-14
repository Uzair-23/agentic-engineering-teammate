from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, model_validator


def _extract_login(raw: Any) -> str | None:
    if isinstance(raw, dict):
        login = raw.get("login")
        return str(login) if isinstance(login, str) and login else None
    if isinstance(raw, str) and raw:
        return raw
    return None


class GitHubInstallation(BaseModel):
    """GitHub App installation metadata."""

    model_config = ConfigDict(extra="ignore")

    id: int
    account_login: str
    account_type: str
    permissions: dict[str, str] = Field(default_factory=dict)
    repository_selection: str = "selected"
    suspended_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def _flatten_account(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        account = normalized.get("account")
        if isinstance(account, dict):
            normalized.setdefault("account_login", account.get("login"))
            normalized.setdefault("account_type", account.get("type"))
        return normalized


class GitHubRepository(BaseModel):
    """Minimal repository metadata returned by GitHub."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: int
    owner: str
    name: str
    full_name: str
    private: bool = False
    default_branch: str = "main"
    language: str | None = None
    size_kb: int = Field(default=0, alias="size")
    archived: bool = False
    disabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize_owner_and_size(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        owner = normalized.get("owner")
        if isinstance(owner, dict):
            login = owner.get("login")
            if isinstance(login, str):
                normalized["owner"] = login
        if "size_kb" in normalized and "size" not in normalized:
            normalized["size"] = normalized["size_kb"]
        return normalized


class PaginatedRepositories(BaseModel):
    """Paginated list of repositories accessible to an installation."""

    model_config = ConfigDict(extra="ignore")

    items: list[GitHubRepository]
    total_count: int
    page: int
    per_page: int
    has_next: bool


class GitHubLabel(BaseModel):
    """Issue label metadata."""

    model_config = ConfigDict(extra="ignore")

    name: str
    color: str | None = None


class GitHubIssue(BaseModel):
    """Minimal GitHub issue metadata (pull requests excluded)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: int
    number: int
    title: str
    body: str | None = None
    state: Literal["open", "closed"]
    labels: list[GitHubLabel] = Field(default_factory=list)
    author_login: str | None = None
    comments_count: int = Field(default=0, alias="comments")
    html_url: AnyHttpUrl
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _normalize_issue_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "author_login" not in normalized:
            normalized["author_login"] = _extract_login(normalized.get("user"))
        if "comments_count" in normalized and "comments" not in normalized:
            normalized["comments"] = normalized["comments_count"]
        return normalized


class PaginatedIssues(BaseModel):
    """Paginated list of GitHub issues (excluding pull requests)."""

    model_config = ConfigDict(extra="ignore")

    items: list[GitHubIssue]
    page: int
    per_page: int
    has_next: bool


class GitHubIssueComment(BaseModel):
    """Minimal GitHub issue comment metadata."""

    model_config = ConfigDict(extra="ignore")

    id: int
    body: str
    author_login: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _normalize_comment_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        if "author_login" not in normalized:
            normalized["author_login"] = _extract_login(normalized.get("user"))
        return normalized
