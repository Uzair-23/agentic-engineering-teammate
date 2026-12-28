from __future__ import annotations

import re
import time
import uuid
from collections.abc import Iterable

import structlog
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.metrics import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
    normalize_http_path,
)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LOGGER = structlog.stdlib.get_logger("app.http")


def resolve_request_id(headers: Iterable[tuple[bytes, bytes]]) -> str:
    """Return a validated inbound X-Request-ID or generate a fresh UUID4 hex ID."""
    for name, raw_value in headers:
        if name.lower() == b"x-request-id":
            candidate = raw_value.decode("latin-1")
            if _SAFE_REQUEST_ID_RE.fullmatch(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class RequestIdMiddleware:
    """ASGI middleware that binds X-Request-ID to logs and echoes it on responses."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(scope.get("headers", ()))
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["request_id"] = request_id

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        status_code = 500
        started_at = time.perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_s = max(0.0, time.perf_counter() - started_at)
            duration_ms = round(duration_s * 1000.0, 2)
            method = str(scope.get("method") or "UNKNOWN")
            raw_path = str(scope.get("path") or "/")
            if raw_path != "/metrics":
                norm_path = normalize_http_path(raw_path)
                HTTP_REQUESTS_TOTAL.inc(
                    method=method,
                    path=norm_path,
                    status_code=str(status_code),
                )
                HTTP_REQUEST_DURATION_SECONDS.observe(
                    duration_s,
                    method=method,
                    path=norm_path,
                )
            _LOGGER.info(
                "http_request",
                method=scope.get("method"),
                path=scope.get("path"),
                status_code=status_code,
                duration_ms=duration_ms,
            )
            structlog.contextvars.clear_contextvars()
