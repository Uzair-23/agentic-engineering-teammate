from __future__ import annotations

import asyncio

from worker.celery_app import celery_app
from worker.runner import run_investigation_async, run_resume_async, sweep_approvals_async


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.run_investigation",
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_investigation(task_id: str, run_id: str) -> str:
    """Celery entrypoint for idempotent issue investigation runs."""
    return asyncio.run(run_investigation_async(task_id, run_id))


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.resume_run",
    acks_late=True,
    reject_on_worker_lost=True,
)
def resume_run(run_id: str, approval_id: str) -> str:
    """Celery entrypoint for resuming checkpointed runs after an approval decision."""
    return asyncio.run(run_resume_async(run_id, approval_id))


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.sweep_approvals",
    acks_late=True,
    reject_on_worker_lost=True,
)
def sweep_approvals() -> dict[str, int]:
    """Periodic beat task expiring timed-out approvals and retrying unapplied decisions."""
    return asyncio.run(sweep_approvals_async())
