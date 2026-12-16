from __future__ import annotations

from typing import Any
from uuid import UUID

from app.models import AgentEvent, ToolExecution
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record_event(
        self,
        run_id: UUID,
        *,
        agent: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        async with self._session_factory() as session:
            session.add(
                AgentEvent(
                    run_id=run_id,
                    agent=agent,
                    event_type=event_type,
                    payload=payload,
                )
            )
            await session.commit()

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
