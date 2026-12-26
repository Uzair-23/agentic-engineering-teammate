from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import AppSettings, CurrentUser, DbSession
from app.api.v1.tasks import _coerce_int, _get_owned_task
from app.models import AgentEvent, Task
from app.schemas.dashboard import (
    LlmModelLimits,
    LlmModelUsage24h,
    LlmUsage24hResponse,
    LlmUsageBreakdownItem,
    StageDurationItem,
    TaskUsageResponse,
)

router = APIRouter(tags=["usage"])


def _compute_cost_usd(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    price_table: dict[str, dict[str, float]],
) -> float | None:
    entry = price_table.get(model)
    if entry is None:
        return None
    input_cost = (input_tokens / 1_000_000.0) * entry["input_per_mtok"]
    output_cost = (output_tokens / 1_000_000.0) * entry["output_per_mtok"]
    return round(input_cost + output_cost, 6)


def _aggregate_breakdown(
    events: list[AgentEvent],
    *,
    key_field: str,
    price_table: dict[str, dict[str, float]],
) -> list[LlmUsageBreakdownItem]:
    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "latency_ms": 0,
            "cost_known": True,
            "cost_usd": 0.0,
        }
    )
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        key = str(payload.get(key_field) or "unknown")
        model = str(payload.get("model") or "unknown")
        inp = _coerce_int(payload.get("input_tokens"))
        out = _coerce_int(payload.get("output_tokens"))
        reasoning = _coerce_int(payload.get("reasoning_tokens"))
        total = _coerce_int(payload.get("total_tokens")) or (inp + out + reasoning)
        latency = _coerce_int(payload.get("latency_ms"))

        bucket = buckets[key]
        bucket["calls"] += 1
        bucket["input_tokens"] += inp
        bucket["output_tokens"] += out
        bucket["reasoning_tokens"] += reasoning
        bucket["total_tokens"] += total
        bucket["latency_ms"] += latency

        call_cost = _compute_cost_usd(
            model=model,
            input_tokens=inp,
            output_tokens=out,
            price_table=price_table,
        )
        if call_cost is None:
            bucket["cost_known"] = False
        else:
            bucket["cost_usd"] += call_cost

    items: list[LlmUsageBreakdownItem] = []
    for key in sorted(buckets):
        b = buckets[key]
        items.append(
            LlmUsageBreakdownItem(
                key=key,
                calls=b["calls"],
                input_tokens=b["input_tokens"],
                output_tokens=b["output_tokens"],
                reasoning_tokens=b["reasoning_tokens"],
                total_tokens=b["total_tokens"],
                latency_ms=b["latency_ms"],
                estimated_cost_usd=round(b["cost_usd"], 6) if b["cost_known"] else None,
            )
        )
    return items


def _compute_stage_durations(events: list[AgentEvent]) -> list[StageDurationItem]:
    transitions = [e for e in events if e.event_type == "node_transition"]
    if len(transitions) < 2:
        return []
    durations: dict[str, int] = defaultdict(int)
    for idx in range(len(transitions) - 1):
        curr = transitions[idx]
        nxt = transitions[idx + 1]
        payload = curr.payload if isinstance(curr.payload, dict) else {}
        stage = str(payload.get("to_stage") or payload.get("node") or "unknown")
        delta_ms = max(0, int((nxt.created_at - curr.created_at).total_seconds() * 1000))
        durations[stage] += delta_ms
    return [StageDurationItem(stage=stage, duration_ms=ms) for stage, ms in durations.items()]


@router.get("/tasks/{task_id}/usage", response_model=TaskUsageResponse)
async def get_task_usage(
    task_id: UUID,
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> TaskUsageResponse:
    """Return per-node and per-model LLM usage and stage durations for a task."""
    await _get_owned_task(session, task_id, current_user.id)

    events = list(
        (
            await session.execute(
                select(AgentEvent)
                .where(
                    AgentEvent.task_id == task_id,
                    AgentEvent.event_type.in_(("llm_call", "node_transition")),
                )
                .order_by(AgentEvent.seq.asc())
            )
        )
        .scalars()
        .all()
    )

    llm_events = [e for e in events if e.event_type == "llm_call"]
    by_node = _aggregate_breakdown(
        llm_events, key_field="node", price_table=settings.LLM_PRICE_TABLE
    )
    by_model = _aggregate_breakdown(
        llm_events, key_field="model", price_table=settings.LLM_PRICE_TABLE
    )
    stage_durations = _compute_stage_durations(events)

    total_calls = sum(item.calls for item in by_model)
    total_input = sum(item.input_tokens for item in by_model)
    total_output = sum(item.output_tokens for item in by_model)
    total_reasoning = sum(item.reasoning_tokens for item in by_model)
    total_tokens = sum(item.total_tokens for item in by_model)
    total_latency = sum(item.latency_ms for item in by_model)

    if not by_model:
        total_cost: float | None = None
    elif all(item.estimated_cost_usd is not None for item in by_model):
        total_cost = round(sum(item.estimated_cost_usd or 0.0 for item in by_model), 6)
    else:
        total_cost = None

    return TaskUsageResponse(
        task_id=task_id,
        total_calls=total_calls,
        input_tokens=total_input,
        output_tokens=total_output,
        reasoning_tokens=total_reasoning,
        total_tokens=total_tokens,
        total_latency_ms=total_latency,
        estimated_cost_usd=total_cost,
        by_node=by_node,
        by_model=by_model,
        stage_durations=stage_durations,
    )


@router.get("/usage/llm", response_model=LlmUsage24hResponse)
async def get_llm_usage_24h(
    current_user: CurrentUser,
    session: DbSession,
    settings: AppSettings,
) -> LlmUsage24hResponse:
    """Return 24-hour local LLM usage estimates per model alongside configured limits."""
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    events = (
        (
            await session.execute(
                select(AgentEvent)
                .join(Task, AgentEvent.task_id == Task.id)
                .where(
                    Task.created_by == current_user.id,
                    AgentEvent.event_type == "llm_call",
                    AgentEvent.created_at >= cutoff,
                )
            )
        )
        .scalars()
        .all()
    )

    configured_limits: dict[str, tuple[str, LlmModelLimits]] = {
        settings.LLM_PRIMARY_MODEL: (
            "primary",
            LlmModelLimits(
                rpm=settings.LLM_PRIMARY_RPM,
                rpd=settings.LLM_PRIMARY_RPD,
                tpm=settings.LLM_PRIMARY_TPM,
                tpd=settings.LLM_PRIMARY_TPD,
            ),
        )
    }
    if settings.LLM_FALLBACK_ENABLED and settings.LLM_FALLBACK_MODEL:
        configured_limits[settings.LLM_FALLBACK_MODEL] = (
            "fallback",
            LlmModelLimits(
                rpm=settings.LLM_FALLBACK_RPM,
                rpd=settings.LLM_FALLBACK_RPD,
                tpm=settings.LLM_FALLBACK_TPM,
                tpd=settings.LLM_FALLBACK_TPD,
            ),
        )

    counts: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "requests": 0,
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "total": 0,
        }
    )
    for event in events:
        payload = event.payload if isinstance(event.payload, dict) else {}
        model = str(payload.get("model") or "unknown")
        inp = _coerce_int(payload.get("input_tokens"))
        out = _coerce_int(payload.get("output_tokens"))
        reasoning = _coerce_int(payload.get("reasoning_tokens"))
        total = _coerce_int(payload.get("total_tokens")) or (inp + out + reasoning)
        c = counts[model]
        c["requests"] += 1
        c["input"] += inp
        c["output"] += out
        c["reasoning"] += reasoning
        c["total"] += total

    all_models = sorted(set(configured_limits.keys()) | set(counts.keys()))
    items: list[LlmModelUsage24h] = []
    for model in all_models:
        c = counts.get(model, {"requests": 0, "input": 0, "output": 0, "reasoning": 0, "total": 0})
        role, limits = configured_limits.get(model, (None, None))
        items.append(
            LlmModelUsage24h(
                model=model,
                role=role,
                requests_24h=c["requests"],
                input_tokens_24h=c["input"],
                output_tokens_24h=c["output"],
                reasoning_tokens_24h=c["reasoning"],
                total_tokens_24h=c["total"],
                limits=limits,
            )
        )

    return LlmUsage24hResponse(models=items)
