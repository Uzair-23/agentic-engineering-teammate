from __future__ import annotations

from enum import StrEnum

from sqlalchemy import Enum as SAEnum


class TaskStatus(StrEnum):
    """Explicit task lifecycle statuses defined in AGENTS.md section 5.3."""

    CREATED = "CREATED"
    QUEUED = "QUEUED"
    ANALYZING = "ANALYZING"
    AWAITING_PLAN_APPROVAL = "AWAITING_PLAN_APPROVAL"
    PLANNING_APPROVED = "PLANNING_APPROVED"
    CODING = "CODING"
    TESTING = "TESTING"
    REVIEWING = "REVIEWING"
    AWAITING_HUMAN_REVIEW = "AWAITING_HUMAN_REVIEW"
    CREATING_PR = "CREATING_PR"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TASK_STATUS_ENUM = SAEnum(
    TaskStatus,
    name="task_status",
    native_enum=True,
    create_constraint=True,
    validate_strings=True,
)


class WebhookDeliveryStatus(StrEnum):
    """Processing states for received GitHub webhook deliveries."""

    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


WEBHOOK_DELIVERY_STATUS_ENUM = SAEnum(
    WebhookDeliveryStatus,
    name="webhook_delivery_status",
    values_callable=lambda enum_cls: [member.value for member in enum_cls],
    native_enum=True,
    create_constraint=True,
    validate_strings=True,
)
