from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import redact_sensitive_fields
from app.models import AuditLog


def current_request_id() -> str | None:
    """Return the active request_id bound in structlog contextvars, if any."""
    ctx = structlog.contextvars.get_contextvars()
    req_id = ctx.get("request_id")
    return str(req_id) if req_id is not None else None


async def record_audit_log(
    session: AsyncSession,
    *,
    actor_user_id: UUID | None,
    actor_type: str,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    result: str = "success",
    request_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    """Append an immutable audit_log entry with sensitive fields redacted."""
    sanitized_meta = dict(redact_sensitive_fields(None, "info", dict(metadata))) if metadata else {}
    entry = AuditLog(
        actor_user_id=actor_user_id,
        actor_type=actor_type,
        action=action,
        target_type=target_type,
        target_id=target_id,
        result=result,
        request_id=request_id if request_id is not None else current_request_id(),
        metadata_json=sanitized_meta,
    )
    session.add(entry)
    return entry
