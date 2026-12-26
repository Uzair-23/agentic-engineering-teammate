from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import structlog
from app.models import AgentEvent, Task, TaskRun, ToolExecution
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_LOGGER = structlog.get_logger("worker.audit")

_SAFE_LLM_EVENT_KEYS: tuple[str, ...] = (
    "task_id",
    "run_id",
    "node",
    "provider",
    "model",
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens",
    "latency_ms",
    "retries",
    "estimated_cost",
    "fallback_used",
    "outcome",
)


class AuditRecorder:
    """Persists AgentEvent and ToolExecution rows for worker activity."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        redis_client: Redis | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis_client = redis_client
        self._run_meta_cache: dict[UUID, tuple[UUID, UUID | None]] = {}

    async def _resolve_run_meta(
        self,
        session: AsyncSession,
        run_id: UUID,
    ) -> tuple[UUID, UUID | None] | None:
        cached = self._run_meta_cache.get(run_id)
        if cached is not None:
            return cached
        try:
            row = (
                await session.execute(
                    select(TaskRun.task_id, Task.created_by)
                    .join(Task, TaskRun.task_id == Task.id)
                    .where(TaskRun.id == run_id)
                )
            ).first()
        except Exception:
            return None
        if row is None:
            return None
        if hasattr(row, "task_id"):
            meta: tuple[UUID, UUID | None] = (row.task_id, None)
        else:
            meta = (row[0], row[1])
        self._run_meta_cache[run_id] = meta
        return meta

    async def _publish_wakeup(
        self,
        *,
        task_id: UUID,
        user_id: UUID | None,
        seq: int | None,
        event_type: str,
    ) -> None:
        if self._redis_client is None:
            return
        message = json.dumps(
            {"task_id": str(task_id), "seq": seq, "type": event_type},
            separators=(",", ":"),
        )
        try:
            await self._redis_client.publish(f"stream:task:{task_id}", message)
            if user_id is not None:
                await self._redis_client.publish(f"stream:user:{user_id}", message)
        except Exception as exc:
            _LOGGER.warning(
                "worker_stream_wakeup_publish_failed",
                task_id=str(task_id),
                error=str(exc),
            )

    async def record_event(
        self,
        run_id: UUID,
        *,
        agent: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        meta: tuple[UUID, UUID | None] | None = None
        event_seq: int | None = None
        async with self._session_factory() as session:
            meta = await self._resolve_run_meta(session, run_id)
            event = AgentEvent(
                run_id=run_id,
                agent=agent,
                event_type=event_type,
                payload=payload,
                **({"task_id": meta[0]} if meta is not None else {}),
            )
            session.add(event)
            await session.commit()
            event_seq = getattr(event, "seq", None)

        if meta is not None:
            await self._publish_wakeup(
                task_id=meta[0],
                user_id=meta[1],
                seq=event_seq,
                event_type=event_type,
            )

    async def record_node_transition(
        self,
        run_id: UUID,
        *,
        node: str,
        from_stage: str | None,
        to_stage: str,
        status: str,
    ) -> None:
        await self.record_event(
            run_id,
            agent="worker",
            event_type="node_transition",
            payload={
                "node": node,
                "from_stage": from_stage,
                "to_stage": to_stage,
                "status": status,
            },
        )

    async def record_tool_execution(
        self,
        run_id: UUID,
        *,
        tool_name: str,
        input_summary: dict[str, Any],
        status: str,
        duration_ms: int | None,
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                ToolExecution(
                    run_id=run_id,
                    tool_name=tool_name,
                    input_summary=input_summary,
                    status=status,
                    duration_ms=duration_ms,
                )
            )
            await session.commit()

    async def record_llm_call(self, run_id: UUID, payload: dict[str, Any]) -> None:
        """Persist LLM usage metadata without ever storing prompt or completion text."""
        safe_payload = {k: payload[k] for k in _SAFE_LLM_EVENT_KEYS if k in payload}
        await self.record_event(
            run_id,
            agent="llm_router",
            event_type="llm_call",
            payload=safe_payload,
        )

    async def record_rate_limit_wait(self, run_id: UUID, payload: dict[str, Any]) -> None:
        """Persist an event whenever the LLM router waits on a rate-limit window."""
        safe_payload = {
            "task_id": payload.get("task_id"),
            "run_id": payload.get("run_id"),
            "node": payload.get("node"),
            "provider": payload.get("provider"),
            "model": payload.get("model"),
            "limit_kind": payload.get("limit_kind"),
            "wait_seconds": payload.get("wait_seconds"),
        }
        await self.record_event(
            run_id,
            agent="llm_router",
            event_type="llm_rate_limit_wait",
            payload=safe_payload,
        )
