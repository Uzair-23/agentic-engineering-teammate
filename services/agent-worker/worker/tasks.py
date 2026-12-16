from __future__ import annotations

import asyncio

from worker.celery_app import celery_app
from worker.runner import run_investigation_async


@celery_app.task(  # type: ignore[untyped-decorator]
    name="agent_worker.run_investigation",
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_investigation(task_id: str, run_id: str) -> str:
    """Celery entrypoint for idempotent issue investigation runs."""
    return asyncio.run(run_investigation_async(task_id, run_id))
