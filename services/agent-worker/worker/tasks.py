from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from celery import Task as CeleryTask

from core.config import load_worker_settings
from worker.celery_app import celery_app
from worker.runner import (
    record_dead_letter_async,
    run_investigation_async,
    run_resume_async,
    sweep_approvals_async,
    sweep_stuck_runs_async,
)


def _run_with_bounded_retries(
    celery_task: CeleryTask,
    *,
    task_name: str,
    coro_fn: Any,
    task_id: str | None = None,
    run_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> Any:
    """Execute a Celery async entrypoint with bounded retries and dead-letter recording."""
    max_retries = load_worker_settings().CELERY_TASK_MAX_RETRIES
    try:
        coro: Coroutine[Any, Any, Any] = coro_fn()
        return asyncio.run(coro)
    except Exception as exc:
        retries = int(getattr(celery_task.request, "retries", 0))
        if retries < max_retries:
            countdown = min(60, 2**retries)
            raise celery_task.retry(
                exc=exc,
                max_retries=max_retries,
                countdown=countdown,
            ) from exc
        asyncio.run(
            record_dead_letter_async(
                task_name=task_name,
                task_id=task_id,
                run_id=run_id,
                celery_task_id=getattr(celery_task.request, "id", None),
                error_summary=f"{type(exc).__name__}: {exc}"[:500],
                attempts=retries + 1,
                payload=payload or {},
            )
        )
        raise


@celery_app.task(  # type: ignore[untyped-decorator]
    bind=True,
    name="agent_worker.run_investigation",
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_investigation(self: CeleryTask, task_id: str, run_id: str) -> str:
    """Celery entrypoint for idempotent issue investigation runs."""
    return str(
        _run_with_bounded_retries(
            self,
            task_name="agent_worker.run_investigation",
            coro_fn=lambda: run_investigation_async(task_id, run_id),
            task_id=task_id,
            run_id=run_id,
            payload={"task_id": task_id, "run_id": run_id},
        )
    )


@celery_app.task(  # type: ignore[untyped-decorator]
    bind=True,
    name="agent_worker.resume_run",
    acks_late=True,
    reject_on_worker_lost=True,
)
def resume_run(self: CeleryTask, run_id: str, approval_id: str) -> str:
    """Celery entrypoint for resuming checkpointed runs after an approval decision."""
    return str(
        _run_with_bounded_retries(
            self,
            task_name="agent_worker.resume_run",
            coro_fn=lambda: run_resume_async(run_id, approval_id),
            run_id=run_id,
            payload={"run_id": run_id, "approval_id": approval_id},
        )
    )


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.sweep_approvals",
    acks_late=True,
    reject_on_worker_lost=True,
)
def sweep_approvals() -> dict[str, int]:
    """Periodic beat task expiring timed-out approvals and retrying unapplied decisions."""
    return asyncio.run(sweep_approvals_async())


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.sweep_stuck_runs",
    acks_late=True,
    reject_on_worker_lost=True,
)
def sweep_stuck_runs() -> dict[str, int]:
    """Periodic beat task detecting stalled running TaskRuns and recovering or failing them."""
    return asyncio.run(sweep_stuck_runs_async())
