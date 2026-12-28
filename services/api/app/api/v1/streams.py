from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import AppSettings, CurrentUser, RedisClient
from app.core.metrics import SSE_CONNECTIONS_ACTIVE, SSE_CONNECTIONS_TOTAL
from app.models import AgentEvent, Approval, Task, TaskRun, TaskStatus
from app.services.event_stream import (
    acquire_user_stream_slot,
    build_event_envelope,
    format_sse_frame,
    release_user_stream_slot,
    serialize_task_state_payload,
    task_stream_channel,
    user_stream_channel,
)

router = APIRouter(tags=["streams"])

_TERMINAL_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED}
)
_ATTENTION_STATUSES: frozenset[TaskStatus] = frozenset(
    {TaskStatus.AWAITING_PLAN_APPROVAL, TaskStatus.AWAITING_HUMAN_REVIEW}
)

_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _parse_after_seq(last_event_id: str | None, after_seq: int | None) -> int:
    if last_event_id is not None and last_event_id.strip():
        try:
            parsed = int(last_event_id.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Last-Event-ID header must be a non-negative integer",
            ) from exc
        if parsed < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Last-Event-ID header must be non-negative",
            )
        return parsed
    if after_seq is not None:
        return after_seq
    return 0


def _task_needs_attention(task: Task) -> bool:
    if task.status in _ATTENTION_STATUSES:
        return True
    return task.status == TaskStatus.CREATING_PR and task.current_stage == "pr_retry_available"


async def _load_task_and_pending_approval(
    session: AsyncSession,
    task_id: UUID,
) -> tuple[Task | None, Approval | None]:
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if task is None:
        return None, None
    pending_approval = (
        await session.execute(
            select(Approval)
            .join(TaskRun, Approval.run_id == TaskRun.id)
            .where(
                TaskRun.task_id == task_id,
                Approval.status == "pending",
                Approval.decision.is_(None),
            )
            .order_by(Approval.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return task, pending_approval


async def _fetch_events_window(
    session: AsyncSession,
    *,
    task_id: UUID,
    min_seq_exclusive: int,
    limit: int = 200,
) -> list[AgentEvent]:
    stmt = (
        select(AgentEvent)
        .where(
            AgentEvent.task_id == task_id,
            AgentEvent.seq > min_seq_exclusive,
        )
        .order_by(AgentEvent.seq.asc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


@router.get("/tasks/{task_id}/stream")
async def stream_task_events(
    task_id: UUID,
    request: Request,
    current_user: CurrentUser,
    settings: AppSettings,
    redis_client: RedisClient,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    after_seq: Annotated[int | None, Query(ge=0)] = None,
) -> StreamingResponse:
    """Stream persisted and live events for a single task via SSE."""
    cursor_start = _parse_after_seq(last_event_id, after_seq)
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.db_session_factory

    async with session_factory() as session:
        task, _ = await _load_task_and_pending_approval(session, task_id)
        if task is None or task.created_by != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Task not found",
            )

    acquired = await acquire_user_stream_slot(
        redis_client,
        user_id=current_user.id,
        max_concurrent=settings.SSE_MAX_CONCURRENT_STREAMS_PER_USER,
    )
    if not acquired:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many concurrent SSE streams for this user",
            headers={"Retry-After": "5"},
        )
    SSE_CONNECTIONS_TOTAL.inc(stream_type="task")
    SSE_CONNECTIONS_ACTIVE.inc(stream_type="task")

    overlap_window = settings.SSE_OVERLAP_WINDOW_SIZE
    heartbeat_seconds = settings.SSE_HEARTBEAT_SECONDS
    max_lifetime_seconds = settings.SSE_MAX_STREAM_SECONDS
    max_data_bytes = settings.EVENT_DATA_MAX_BYTES

    async def _event_generator() -> AsyncIterator[str]:
        pubsub = redis_client.pubsub()
        channel = task_stream_channel(task_id)
        await pubsub.subscribe(channel)

        max_seq = cursor_start
        seen_seqs: set[int] = set()
        seen_order: deque[int] = deque()
        max_seen_cache = max(200, overlap_window * 8)
        last_state_key: tuple[str, str | None, UUID | None] | None = None
        started_at = time.monotonic()
        last_emit_at = started_at

        def _remember_seq(seq_val: int) -> None:
            if seq_val in seen_seqs:
                return
            seen_seqs.add(seq_val)
            seen_order.append(seq_val)
            while len(seen_order) > max_seen_cache:
                evicted = seen_order.popleft()
                seen_seqs.discard(evicted)

        try:
            while True:
                if await request.is_disconnected():
                    break

                # Query DB using an overlap window above cursor_start so out-of-order
                # identity commits are never missed.
                query_floor = (
                    cursor_start
                    if max_seq <= cursor_start
                    else max(cursor_start, max_seq - overlap_window)
                )

                async with session_factory() as session:
                    current_task, pending_approval = await _load_task_and_pending_approval(
                        session, task_id
                    )
                    if current_task is None:
                        break
                    rows = await _fetch_events_window(
                        session,
                        task_id=task_id,
                        min_seq_exclusive=query_floor,
                    )

                emitted_any = False
                for row in rows:
                    if row.seq in seen_seqs:
                        continue
                    _remember_seq(row.seq)
                    if row.seq > max_seq:
                        max_seq = row.seq
                    envelope = build_event_envelope(
                        row,
                        task=current_task,
                        max_bytes=max_data_bytes,
                    )
                    yield format_sse_frame(
                        event=envelope.type,
                        event_id=row.seq,
                        data=envelope.model_dump_json(),
                    )
                    last_emit_at = time.monotonic()
                    emitted_any = True

                pending_id = pending_approval.id if pending_approval is not None else None
                state_key = (
                    current_task.status.value,
                    current_task.current_stage,
                    pending_id,
                )
                if state_key != last_state_key:
                    last_state_key = state_key
                    state_payload = serialize_task_state_payload(
                        current_task,
                        pending_approval_id=pending_id,
                        pending_approval_type=(
                            pending_approval.approval_type if pending_approval else None
                        ),
                        pending_approval_expires_at=(
                            pending_approval.expires_at if pending_approval else None
                        ),
                    )
                    yield format_sse_frame(
                        event="task_state",
                        event_id=max_seq if max_seq > 0 else None,
                        data=json.dumps(state_payload, separators=(",", ":")),
                    )
                    last_emit_at = time.monotonic()
                    emitted_any = True

                if current_task.status in _TERMINAL_STATUSES:
                    # Final drain in case an event committed concurrently.
                    async with session_factory() as session:
                        drain_floor = max(cursor_start, max_seq - overlap_window)
                        drain_rows = await _fetch_events_window(
                            session,
                            task_id=task_id,
                            min_seq_exclusive=drain_floor,
                        )
                    for row in drain_rows:
                        if row.seq in seen_seqs:
                            continue
                        _remember_seq(row.seq)
                        if row.seq > max_seq:
                            max_seq = row.seq
                        envelope = build_event_envelope(
                            row,
                            task=current_task,
                            max_bytes=max_data_bytes,
                        )
                        yield format_sse_frame(
                            event=envelope.type,
                            event_id=row.seq,
                            data=envelope.model_dump_json(),
                        )

                    yield format_sse_frame(
                        event="end",
                        event_id=max_seq if max_seq > 0 else None,
                        data=json.dumps(
                            {
                                "task_id": str(task_id),
                                "status": current_task.status.value,
                                "last_seq": max_seq,
                            },
                            separators=(",", ":"),
                        ),
                    )
                    break

                now = time.monotonic()
                if now - started_at >= max_lifetime_seconds:
                    yield format_sse_frame(
                        event="reconnect",
                        retry_ms=1000,
                        event_id=max_seq if max_seq > 0 else None,
                        data=json.dumps(
                            {"reason": "max_lifetime", "last_seq": max_seq},
                            separators=(",", ":"),
                        ),
                    )
                    break

                if not emitted_any and now - last_emit_at >= heartbeat_seconds:
                    yield ": heartbeat\n\n"
                    last_emit_at = now

                # Wait briefly for a Redis wake-up or fall back to periodic DB check.
                try:
                    await pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=min(1.0, float(heartbeat_seconds)),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.5)
        finally:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(channel)
            with contextlib.suppress(Exception):
                await pubsub.aclose()  # type: ignore[no-untyped-call]
            SSE_CONNECTIONS_ACTIVE.dec(stream_type="task")
            await release_user_stream_slot(redis_client, user_id=current_user.id)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.get("/stream")
async def stream_user_tasks(
    request: Request,
    current_user: CurrentUser,
    settings: AppSettings,
    redis_client: RedisClient,
) -> StreamingResponse:
    """User-level SSE stream of compact task summaries for the dashboard."""
    acquired = await acquire_user_stream_slot(
        redis_client,
        user_id=current_user.id,
        max_concurrent=settings.SSE_MAX_CONCURRENT_STREAMS_PER_USER,
    )
    if not acquired:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many concurrent SSE streams for this user",
            headers={"Retry-After": "5"},
        )
    SSE_CONNECTIONS_TOTAL.inc(stream_type="user")
    SSE_CONNECTIONS_ACTIVE.inc(stream_type="user")

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.db_session_factory
    heartbeat_seconds = settings.SSE_HEARTBEAT_SECONDS
    max_lifetime_seconds = settings.SSE_MAX_STREAM_SECONDS

    async def _user_generator() -> AsyncIterator[str]:
        pubsub = redis_client.pubsub()
        channel = user_stream_channel(current_user.id)
        await pubsub.subscribe(channel)
        started_at = time.monotonic()
        last_emit_at = started_at
        last_seen: dict[UUID, tuple[str, str | None, bool]] = {}

        async def _emit_changed_summaries(target_task_id: UUID | None = None) -> list[str]:
            frames: list[str] = []
            async with session_factory() as session:
                stmt = select(Task).where(Task.created_by == current_user.id)
                if target_task_id is not None:
                    stmt = stmt.where(Task.id == target_task_id)
                else:
                    stmt = stmt.order_by(Task.updated_at.desc()).limit(50)
                tasks = (await session.execute(stmt)).scalars().all()

            for task in tasks:
                needs_attn = _task_needs_attention(task)
                sig = (task.status.value, task.current_stage, needs_attn)
                if last_seen.get(task.id) != sig:
                    last_seen[task.id] = sig
                    payload: dict[str, Any] = {
                        "task_id": str(task.id),
                        "status": task.status.value,
                        "current_stage": task.current_stage,
                        "needs_attention": needs_attn,
                        "updated_at": task.updated_at.isoformat(),
                    }
                    frames.append(
                        format_sse_frame(
                            event="task_summary",
                            data=json.dumps(payload, separators=(",", ":")),
                        )
                    )
            return frames

        try:
            # Initial snapshot of current tasks.
            for frame in await _emit_changed_summaries():
                yield frame
                last_emit_at = time.monotonic()

            while True:
                if await request.is_disconnected():
                    break

                now = time.monotonic()
                if now - started_at >= max_lifetime_seconds:
                    yield format_sse_frame(
                        event="reconnect",
                        retry_ms=1000,
                        data=json.dumps({"reason": "max_lifetime"}, separators=(",", ":")),
                    )
                    break

                target_task_id: UUID | None = None
                woke_up = False
                try:
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=min(1.0, float(heartbeat_seconds)),
                    )
                    if msg and msg.get("type") == "message":
                        woke_up = True
                        raw_data = msg.get("data")
                        if isinstance(raw_data, (bytes, str)):
                            try:
                                parsed = json.loads(raw_data)
                                if isinstance(parsed, dict) and parsed.get("task_id"):
                                    target_task_id = UUID(str(parsed["task_id"]))
                            except (ValueError, TypeError):
                                target_task_id = None
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.5)

                emitted_any = False
                if woke_up:
                    for frame in await _emit_changed_summaries(target_task_id):
                        yield frame
                        last_emit_at = time.monotonic()
                        emitted_any = True

                now = time.monotonic()
                if not emitted_any and now - last_emit_at >= heartbeat_seconds:
                    yield ": heartbeat\n\n"
                    last_emit_at = now
        finally:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(channel)
            with contextlib.suppress(Exception):
                await pubsub.aclose()  # type: ignore[no-untyped-call]
            SSE_CONNECTIONS_ACTIVE.dec(stream_type="user")
            await release_user_stream_slot(redis_client, user_id=current_user.id)

    return StreamingResponse(
        _user_generator(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
