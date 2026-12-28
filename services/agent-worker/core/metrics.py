from __future__ import annotations

import hmac
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from shared_schemas.metrics import MetricsRegistry

worker_metrics_registry = MetricsRegistry()

LLM_CALLS_TOTAL = worker_metrics_registry.counter(
    "worker_llm_calls_total",
    "Total LLM calls routed by model, node, and outcome.",
    ("provider", "model", "node", "outcome"),
)
LLM_TOKENS_TOTAL = worker_metrics_registry.counter(
    "worker_llm_tokens_total",
    "Total LLM tokens consumed by model, node, and token kind.",
    ("provider", "model", "node", "kind"),
)
LLM_CALL_DURATION_SECONDS = worker_metrics_registry.histogram(
    "worker_llm_call_duration_seconds",
    "LLM call duration in seconds by model and node.",
    ("provider", "model", "node"),
)
LLM_RATE_LIMIT_WAIT_SECONDS_TOTAL = worker_metrics_registry.counter(
    "worker_llm_rate_limit_wait_seconds_total",
    "Total rate-limit wait time in seconds by model and limit kind.",
    ("provider", "model", "limit_kind"),
)
SANDBOX_OPERATIONS_TOTAL = worker_metrics_registry.counter(
    "worker_sandbox_operations_total",
    "Total sandbox lifecycle and policy operations.",
    ("operation", "outcome"),
)
SANDBOX_DURATION_SECONDS = worker_metrics_registry.histogram(
    "worker_sandbox_duration_seconds",
    "Sandbox operation duration in seconds.",
    ("operation", "outcome"),
)
CACHE_LOOKUPS_TOTAL = worker_metrics_registry.counter(
    "worker_cache_lookups_total",
    "Deterministic cache hits and misses.",
    ("cache_name", "result"),
)
STUCK_RUNS_DETECTED_TOTAL = worker_metrics_registry.counter(
    "worker_stuck_runs_detected_total",
    "Stuck runs detected by the watchdog.",
    ("action",),
)
DEAD_LETTERS_RECORDED_TOTAL = worker_metrics_registry.counter(
    "worker_dead_letters_recorded_total",
    "Celery jobs moved to the dead-letter queue.",
    ("task_name",),
)
PR_CREATION_ATTEMPTS_TOTAL = worker_metrics_registry.counter(
    "worker_pr_creation_attempts_total",
    "PR creation outcomes in the worker.",
    ("outcome",),
)

_metrics_server: ThreadingHTTPServer | None = None
_metrics_lock = threading.Lock()


def build_metrics_handler(*, metrics_token: str | None = None) -> type[BaseHTTPRequestHandler]:
    """Create an HTTP handler serving /metrics with internal-only proxy rejection."""

    class _MetricsHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/metrics":
                self.send_response(404)
                self.end_headers()
                return
            for header in ("x-forwarded-for", "x-forwarded-host", "forwarded"):
                if header in self.headers:
                    self.send_response(403)
                    self.end_headers()
                    return
            if metrics_token is not None:
                expected = f"Bearer {metrics_token}"
                actual = self.headers.get("authorization", "")
                if not hmac.compare_digest(actual, expected):
                    self.send_response(403)
                    self.end_headers()
                    return
            body = worker_metrics_registry.render_prometheus_text().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    return _MetricsHandler


def start_worker_metrics_server(
    *,
    host: str = "127.0.0.1",
    port: int = 9101,
    metrics_token: str | None = None,
) -> ThreadingHTTPServer | None:
    """Start the internal-only worker Prometheus metrics HTTP server once."""
    global _metrics_server
    if port <= 0:
        return None
    with _metrics_lock:
        if _metrics_server is not None:
            return _metrics_server
        server = ThreadingHTTPServer(
            (host, port),
            build_metrics_handler(metrics_token=metrics_token),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        _metrics_server = server
        return server
