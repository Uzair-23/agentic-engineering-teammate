from __future__ import annotations

import asyncio
from typing import Protocol
from uuid import UUID

from celery import Celery

INVESTIGATION_TASK_NAME = "agent_worker.run_investigation"
CANCEL_FLAG_TTL_SECONDS = 7 * 24 * 3600


def derive_celery_task_id(run_id: UUID | str) -> str:
    """Deterministically derive the Celery task ID from a TaskRun ID."""
    return f"run:{run_id}"


def cancel_flag_key(task_id: UUID | str) -> str:
    """Return the Redis key used to signal cancellation for a task."""
    return f"task:cancel:{task_id}"


class TaskEnqueuer(Protocol):
    """Protocol for publishing background task runs to the worker queue."""

    async def enqueue_investigation(self, task_id: UUID, run_id: UUID) -> str:
        """Enqueue an investigation run and return the Celery task ID."""
        ...

    def close(self) -> None:
        """Release any underlying broker connection pool."""
        ...


class CeleryTaskEnqueuer:
    """Redis-backed Celery publisher for investigation runs."""

    def __init__(self, broker_url: str) -> None:
        self._celery = Celery("teammate_api_publisher", broker=broker_url)
        self._celery.conf.update(
            task_ignore_result=True,
            task_serializer="json",
            accept_content=["json"],
            broker_connection_retry_on_startup=False,
            broker_transport_options={
                "max_retries": 0,
                "socket_connect_timeout": 2.0,
                "socket_timeout": 2.0,
            },
        )

    def _send_sync(self, task_id: UUID, run_id: UUID) -> str:
        celery_task_id = derive_celery_task_id(run_id)
        self._celery.send_task(
            INVESTIGATION_TASK_NAME,
            args=[str(task_id), str(run_id)],
            task_id=celery_task_id,
            retry=False,
        )
        return celery_task_id

    async def enqueue_investigation(self, task_id: UUID, run_id: UUID) -> str:
        """Publish run_investigation without blocking the FastAPI event loop."""
        return await asyncio.to_thread(self._send_sync, task_id, run_id)

    def close(self) -> None:
        """Close the Celery broker connection pool."""
        self._celery.close()
