from __future__ import annotations

import os

from celery import Celery
from celery.signals import worker_ready


def build_celery_app(broker_url: str | None = None) -> Celery:
    """Create the Celery application configured for durable Redis-backed execution."""
    resolved_broker = (
        broker_url
        or os.environ.get("CELERY_BROKER_URL")
        or os.environ.get("REDIS_URL")
        or "redis://127.0.0.1:6379/0"
    )
    app = Celery("agent_worker", broker=resolved_broker, include=["worker.tasks"])
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        broker_connection_retry_on_startup=True,
        beat_schedule={
            "sweep-approvals-every-minute": {
                "task": "agent_worker.sweep_approvals",
                "schedule": 60.0,
            },
            "sweep-stuck-runs-every-minute": {
                "task": "agent_worker.sweep_stuck_runs",
                "schedule": float(os.environ.get("STUCK_SWEEP_INTERVAL_SECONDS", "60.0")),
            },
        },
    )
    return app


celery_app = build_celery_app()


@worker_ready.connect  # type: ignore[untyped-decorator]
def _start_metrics_on_worker_ready(**_kwargs: object) -> None:
    from core.config import load_worker_settings
    from core.metrics import start_worker_metrics_server

    try:
        settings = load_worker_settings()
    except Exception:
        return
    token = (
        settings.METRICS_TOKEN.get_secret_value() if settings.METRICS_TOKEN is not None else None
    )
    start_worker_metrics_server(
        host=settings.WORKER_METRICS_HOST,
        port=settings.WORKER_METRICS_PORT,
        metrics_token=token,
    )
