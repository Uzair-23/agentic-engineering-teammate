from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import structlog
from redis.asyncio import Redis
from shared_schemas import EVENT_DATA_MAX_BYTES, EventEnvelope, sanitize_event_data

from app.models import AgentEvent, Task

_LOGGER = structlog.get_logger("api.event_stream")

_ACTIVE_STREAM_TTL_SECONDS = 3600


def task_stream_channel(task_id: UUID | str) -> str:
    """Return the Redis Pub/Sub channel name for a task's live SSE stream."""
    return f"stream:task:{task_id}"


def user_stream_channel(user_id: UUID | str) -> str:
    """Return the Redis Pub/Sub channel name for a user's dashboard SSE stream."""
    return f"stream:user:{user_id}"


def user_active_streams_key(user_id: UUID | str) -> str:
    """Return the Redis counter key tracking concurrent SSE streams for a user."""
    return f"sse:active:{user_id}"


def format_sse_frame(
    *,
    data: str,
    event: str | None = None,
    event_id: str | int | None = None,
    retry_ms: int | None = None,
) -> str:
    """Format a single Server-Sent Events frame."""
    lines: list[str] = []
    if retry_ms is not None:
        lines.append(f"retry: {retry_ms}")
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event is not None:
        lines.append(f"event: {event}")
    for line in data.splitlines() or [""]:
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def build_event_envelope(
    event: AgentEvent,
    *,
    task: Task | None = None,
    max_bytes: int = EVENT_DATA_MAX_BYTES,
) -> EventEnvelope:
    """Convert an AgentEvent ORM row into a versioned, secret-free EventEnvelope."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    stage = payload.get("to_stage") or payload.get("stage")
    if stage is None and task is not None:
        stage = task.current_stage
    status = payload.get("status")
    if status is None and task is not None:
        status = task.status.value
    cleaned_data = sanitize_event_data(payload, max_bytes=max_bytes)
    return EventEnvelope(
        v=1,
        seq=event.seq,
        id=event.id,
        task_id=event.task_id,
        run_id=event.run_id,
        type=event.event_type,
        stage=str(stage) if stage is not None else None,
        status=str(status) if status is not None else None,
        ts=event.created_at,
        data=cleaned_data,
    )


async def publish_stream_wakeup(
    redis_client: Redis | None,
    *,
    task_id: UUID | str,
    user_id: UUID | str | None = None,
    seq: int | None = None,
    event_type: str | None = None,
) -> None:
    """Publish a best-effort Redis Pub/Sub wake-up after committing DB changes."""
    if redis_client is None:
        return
    message = json.dumps(
        {
            "task_id": str(task_id),
            "seq": seq,
            "type": event_type,
        },
        separators=(",", ":"),
    )
    try:
        await redis_client.publish(task_stream_channel(task_id), message)
        if user_id is not None:
            await redis_client.publish(user_stream_channel(user_id), message)
    except Exception as exc:
        _LOGGER.warning(
            "stream_wakeup_publish_failed",
            task_id=str(task_id),
            user_id=str(user_id) if user_id is not None else None,
            error=str(exc),
        )


async def acquire_user_stream_slot(
    redis_client: Redis,
    *,
    user_id: UUID | str,
    max_concurrent: int,
) -> bool:
    """Atomically increment and check a user's concurrent SSE stream count."""
    key = user_active_streams_key(user_id)
    count = int(await redis_client.incr(key))
    await redis_client.expire(key, _ACTIVE_STREAM_TTL_SECONDS)
    if count > max_concurrent:
        await redis_client.decr(key)
        return False
    return True


async def release_user_stream_slot(
    redis_client: Redis,
    *,
    user_id: UUID | str,
) -> None:
    """Decrement a user's concurrent SSE stream count without going below zero."""
    key = user_active_streams_key(user_id)
    try:
        remaining = int(await redis_client.decr(key))
        if remaining <= 0:
            await redis_client.delete(key)
    except Exception as exc:
        _LOGGER.warning(
            "stream_slot_release_failed",
            user_id=str(user_id),
            error=str(exc),
        )


def serialize_task_state_payload(
    task: Task,
    *,
    pending_approval_id: UUID | None = None,
    pending_approval_type: str | None = None,
    pending_approval_expires_at: Any = None,
) -> dict[str, Any]:
    """Build a compact task_state event payload."""
    return {
        "task_id": str(task.id),
        "status": task.status.value,
        "current_stage": task.current_stage,
        "failure_reason": task.failure_reason,
        "pending_approval_id": str(pending_approval_id) if pending_approval_id else None,
        "pending_approval_type": pending_approval_type,
        "pending_approval_expires_at": (
            pending_approval_expires_at.isoformat()
            if pending_approval_expires_at is not None
            else None
        ),
        "updated_at": task.updated_at.isoformat(),
    }
