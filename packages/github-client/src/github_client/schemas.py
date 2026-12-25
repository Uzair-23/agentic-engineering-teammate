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


class GitHubGitCommit(BaseModel):
    """Git Data API commit object."""

    model_config = ConfigDict(extra="ignore")

    sha: str
    tree_sha: str
    parents: list[str] = Field(default_factory=list)
    message: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize_commit_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        tree = normalized.get("tree")
        if isinstance(tree, dict) and isinstance(tree.get("sha"), str):
            normalized.setdefault("tree_sha", tree["sha"])
        raw_parents = normalized.get("parents")
        if isinstance(raw_parents, list) and all(isinstance(p, dict) for p in raw_parents):
            normalized["parents"] = [
                str(p["sha"]) for p in raw_parents if isinstance(p.get("sha"), str)
            ]
        return normalized


class GitHubCreatedBlob(BaseModel):
    """Git Data API created blob reference."""

    model_config = ConfigDict(extra="ignore")

    sha: str
    url: str | None = None


class GitHubTreeEntry(BaseModel):
    """Single file entry for Git Data API tree creation (regular files only)."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    mode: Literal["100644"] = "100644"
    type: Literal["blob"] = "blob"
    sha: str = Field(min_length=40, max_length=40)


class GitHubCreatedTree(BaseModel):
    """Git Data API created tree reference."""

    model_config = ConfigDict(extra="ignore")

    sha: str
    url: str | None = None


class GitHubGitRef(BaseModel):
    """Git Data API reference object."""

    model_config = ConfigDict(extra="ignore")

    ref: str
    object_sha: str
    object_type: str = "commit"

    @model_validator(mode="before")
    @classmethod
    def _normalize_ref_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        obj = normalized.get("object")
        if isinstance(obj, dict):
            if isinstance(obj.get("sha"), str):
                normalized.setdefault("object_sha", obj["sha"])
            if isinstance(obj.get("type"), str):
                normalized.setdefault("object_type", obj["type"])
        return normalized


class GitHubPullRequest(BaseModel):
    """GitHub pull request metadata."""

    model_config = ConfigDict(extra="ignore")

    id: int
    node_id: str
    number: int
    state: Literal["open", "closed"]
    draft: bool = False
    merged: bool = False
    merged_at: datetime | None = None
    title: str
    html_url: AnyHttpUrl
    head_ref: str
    head_sha: str
    base_ref: str
    base_sha: str

    @model_validator(mode="before")
    @classmethod
    def _normalize_pr_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        normalized = dict(data)
        head = normalized.get("head")
        if isinstance(head, dict):
            if isinstance(head.get("ref"), str):
                normalized.setdefault("head_ref", head["ref"])
            if isinstance(head.get("sha"), str):
                normalized.setdefault("head_sha", head["sha"])
        base = normalized.get("base")
        if isinstance(base, dict):
            if isinstance(base.get("ref"), str):
                normalized.setdefault("base_ref", base["ref"])
            if isinstance(base.get("sha"), str):
                normalized.setdefault("base_sha", base["sha"])
        if "merged" not in normalized and normalized.get("merged_at") is not None:
            normalized["merged"] = True
        return normalized


class GitHubCompareResult(BaseModel):
    """Summary of comparing base...head on GitHub."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["identical", "ahead", "behind", "diverged"]
    ahead_by: int = Field(ge=0)
    behind_by: int = Field(ge=0)
    total_commits: int = Field(default=0, ge=0)
    files: list[str] = Field(default_factory=list)
    total_files: int = Field(default=0, ge=0)
    truncated: bool = False
