from __future__ import annotations

import re

from shared_schemas.metrics import MetricsRegistry

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_DIGITS_RE = re.compile(r"/\d+(?=/|$)")

api_metrics_registry = MetricsRegistry()

HTTP_REQUESTS_TOTAL = api_metrics_registry.counter(
    "api_http_requests_total",
    "Total HTTP requests handled by the API.",
    ("method", "path", "status_code"),
)
HTTP_REQUEST_DURATION_SECONDS = api_metrics_registry.histogram(
    "api_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ("method", "path"),
)
SSE_CONNECTIONS_ACTIVE = api_metrics_registry.gauge(
    "api_sse_connections_active",
    "Active SSE stream connections.",
    ("stream_type",),
)
SSE_CONNECTIONS_TOTAL = api_metrics_registry.counter(
    "api_sse_connections_total",
    "Total SSE stream connections opened.",
    ("stream_type",),
)
TASKS_BY_STATUS = api_metrics_registry.gauge(
    "api_tasks_by_status",
    "Current count of tasks grouped by TaskStatus.",
    ("status",),
)
TASKS_BY_OUTCOME = api_metrics_registry.gauge(
    "api_tasks_by_outcome",
    "Current count of terminal tasks grouped by status and failure_reason.",
    ("status", "failure_reason"),
)
STUCK_RUNS_TOTAL = api_metrics_registry.gauge(
    "api_stuck_runs_total",
    "Total stuck-run watchdog events recorded.",
    ("action",),
)
DEAD_LETTERS_TOTAL = api_metrics_registry.gauge(
    "api_dead_letters_total",
    "Total dead-letter records in dead_letters.",
)
PR_CREATIONS_TOTAL = api_metrics_registry.gauge(
    "api_pr_creations_total",
    "Total pull request creation outcomes.",
    ("outcome",),
)
CELERY_QUEUE_DEPTH = api_metrics_registry.gauge(
    "api_celery_queue_depth",
    "Pending jobs in the Celery Redis broker queue.",
    ("queue",),
)


def normalize_http_path(path: str) -> str:
    """Collapse UUIDs and numeric path segments to prevent high-cardinality/PII labels."""
    normalized = _UUID_RE.sub("{id}", path)
    normalized = _DIGITS_RE.sub("/{id}", normalized)
    return normalized[:128] or "/"
