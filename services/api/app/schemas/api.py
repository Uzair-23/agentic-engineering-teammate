from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.enums import TaskStatus


class PaginatedResponse[T](BaseModel):
    """Standard limit/offset paginated list wrapper."""

    items: list[T]
    total: int
    limit: int
    offset: int


class UserRead(BaseModel):
    """Serialized user profile."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    created_at: datetime
    updated_at: datetime


class RepositoryRead(BaseModel):
    """Serialized GitHub repository metadata."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    installation_id: UUID
    github_repo_id: int
    owner: str
    name: str
    default_branch: str
    language: str | None
    is_private: bool
    size_kb: int
    archived: bool
    is_active: bool
    synced_at: datetime | None
    created_at: datetime
    updated_at: datetime


class GitHubInstallUrlResponse(BaseModel):
    """Signed GitHub App installation URL response."""

    install_url: str
    expires_in_seconds: int


class GitHubSyncResponse(BaseModel):
    """Summary returned after manually syncing an installation's repositories."""

    installation_id: UUID
    github_installation_id: int
    synced_count: int
    deactivated_count: int
    synced_at: datetime


class WebhookAckResponse(BaseModel):
    """Acknowledgement payload returned by POST /api/v1/webhooks/github."""

    status: str


class TaskCreate(BaseModel):
    """Request payload for creating a task for a repository issue."""

    repository_id: UUID
    issue_number: int = Field(gt=0)


class TaskRead(BaseModel):
    """Serialized task state."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repository_id: UUID
    issue_number: int
    status: TaskStatus
    current_stage: str | None
    failure_reason: str | None
    created_by: UUID
    idempotency_key: str
    created_at: datetime
    updated_at: datetime


class EventRead(BaseModel):
    """Serialized durable agent timeline event."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    agent: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
