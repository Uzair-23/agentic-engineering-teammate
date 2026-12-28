from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import func, select

from app.core.metrics import (
    CELERY_QUEUE_DEPTH,
    DEAD_LETTERS_TOTAL,
    PR_CREATIONS_TOTAL,
    STUCK_RUNS_TOTAL,
    TASKS_BY_OUTCOME,
    TASKS_BY_STATUS,
    api_metrics_registry,
)
from app.models import AgentEvent, DeadLetter, PullRequest, Task, TaskStatus

router = APIRouter(tags=["metrics"])

_TERMINAL_STATUSES = (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)


def _require_internal_metrics_access(request: Request) -> None:
    """Reject proxied public traffic and enforce optional METRICS_TOKEN."""
    forwarded_headers = ("x-forwarded-for", "x-forwarded-host", "forwarded")
    if any(header in request.headers for header in forwarded_headers):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Metrics endpoint is internal only",
        )
    settings = getattr(request.app.state, "settings", None)
    metrics_token = getattr(settings, "METRICS_TOKEN", None) if settings is not None else None
    if metrics_token is not None:
        expected = f"Bearer {metrics_token.get_secret_value()}"
        actual = request.headers.get("authorization", "")
        if not hmac.compare_digest(actual, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid or missing metrics token",
            )


async def _refresh_db_and_queue_gauges(request: Request) -> None:
    session_factory = getattr(request.app.state, "db_session_factory", None)
    if session_factory is not None:
        try:
            async with session_factory() as session:
                status_rows = (
                    await session.execute(
                        select(Task.status, func.count(Task.id)).group_by(Task.status)
                    )
                ).all()
                seen_statuses: set[str] = set()
                for st, cnt in status_rows:
                    st_val = st.value if hasattr(st, "value") else str(st)
                    seen_statuses.add(st_val)
                    TASKS_BY_STATUS.set(float(cnt), status=st_val)
                for st in TaskStatus:
                    if st.value not in seen_statuses:
                        TASKS_BY_STATUS.set(0.0, status=st.value)

                outcome_rows = (
                    await session.execute(
                        select(Task.status, Task.failure_reason, func.count(Task.id))
                        .where(Task.status.in_(_TERMINAL_STATUSES))
                        .group_by(Task.status, Task.failure_reason)
                    )
                ).all()
                for st, reason, cnt in outcome_rows:
                    st_val = st.value if hasattr(st, "value") else str(st)
                    TASKS_BY_OUTCOME.set(
                        float(cnt),
                        status=st_val,
                        failure_reason=reason or "none",
                    )

                stuck_reenq = int(
                    (
                        await session.execute(
                            select(func.count(AgentEvent.id)).where(
                                AgentEvent.event_type == "run_stuck_reenqueued"
                            )
                        )
                    ).scalar_one_or_none()
                    or 0
                )
                stuck_fail = int(
                    (
                        await session.execute(
                            select(func.count(AgentEvent.id)).where(
                                AgentEvent.event_type == "run_stuck_failed"
                            )
                        )
                    ).scalar_one_or_none()
                    or 0
                )
                STUCK_RUNS_TOTAL.set(float(stuck_reenq), action="reenqueued")
                STUCK_RUNS_TOTAL.set(float(stuck_fail), action="failed")

                dlq_count = int(
                    (await session.execute(select(func.count(DeadLetter.id)))).scalar_one_or_none()
                    or 0
                )
                DEAD_LETTERS_TOTAL.set(float(dlq_count))

                pr_rows = (
                    await session.execute(
                        select(PullRequest.publish_state, func.count(PullRequest.id)).group_by(
                            PullRequest.publish_state
                        )
                    )
                ).all()
                pr_success = 0
                pr_failure = 0
                for pub_state, cnt in pr_rows:
                    if pub_state in {"PUBLISHED", "CREATED"}:
                        pr_success += int(cnt)
                    elif pub_state == "FAILED":
                        pr_failure += int(cnt)
                PR_CREATIONS_TOTAL.set(float(pr_success), outcome="success")
                PR_CREATIONS_TOTAL.set(float(pr_failure), outcome="failure")
        except Exception:
            pass

    redis_client: Any = getattr(request.app.state, "redis_client", None)
    if redis_client is not None:
        try:
            depth = await redis_client.llen("celery")
            CELERY_QUEUE_DEPTH.set(float(depth), queue="celery")
        except Exception:
            pass


@router.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request) -> Response:
    """Internal-only Prometheus metrics endpoint."""
    _require_internal_metrics_access(request)
    await _refresh_db_and_queue_gauges(request)
    return Response(
        content=api_metrics_registry.render_prometheus_text(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
