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


_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_CSRF_EXEMPT_PATHS = frozenset({"/api/v1/webhooks/github"})


def _json_error_body(code: str, message: str) -> bytes:
    import json

    return json.dumps({"detail": {"code": code, "message": message}}).encode("utf-8")


async def _send_json_error(send: Send, status_code: int, code: str, message: str) -> None:
    body = _json_error_body(code, message)
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class RequestSizeLimitMiddleware:
    """Reject HTTP request bodies exceeding MAX_REQUEST_BODY_BYTES with 413."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", ())}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length.decode("ascii")) > self.max_bytes:
                    await _send_json_error(
                        send, 413, "payload_too_large", "Request body exceeds maximum size limit."
                    )
                    return
            except ValueError:
                await _send_json_error(
                    send, 400, "invalid_content_length", "Invalid Content-Length header."
                )
                return

        seen_bytes = 0

        async def bounded_receive() -> Message:
            nonlocal seen_bytes
            message = await receive()
            if message["type"] == "http.request":
                seen_bytes += len(message.get("body", b""))
                if seen_bytes > self.max_bytes:
                    raise ValueError("body_too_large")
            return message

        try:
            await self.app(scope, bounded_receive, send)
        except ValueError as exc:
            if str(exc) == "body_too_large":
                await _send_json_error(
                    send, 413, "payload_too_large", "Request body exceeds maximum size limit."
                )
                return
            raise


class CSRFMiddleware:
    """Enforce Origin + double-submit X-CSRF-Token on cookie-authenticated unsafe requests."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_origins: list[str],
        session_cookie_name: str,
        csrf_cookie_name: str,
    ) -> None:
        self.app = app
        self.allowed_origins = {origin.rstrip("/").lower() for origin in allowed_origins}
        self.session_cookie_name = session_cookie_name
        self.csrf_cookie_name = csrf_cookie_name

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method") or "GET").upper()
        path = str(scope.get("path") or "/")
        if method not in _UNSAFE_HTTP_METHODS or path in _CSRF_EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        raw_headers = {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())
        }
        # Bearer-authenticated service requests do not use browser cookies.
        auth_header = raw_headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            await self.app(scope, receive, send)
            return

        cookie_header = "; ".join(
            v.decode("latin-1") for k, v in scope.get("headers", ()) if k.lower() == b"cookie"
        )
        cookies: dict[str, str] = {}
        for part in cookie_header.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                cookies[k.strip()] = v.strip()

        if self.session_cookie_name not in cookies:
            await self.app(scope, receive, send)
            return

        origin = raw_headers.get("origin", "").rstrip("/").lower()
        if not origin or origin not in self.allowed_origins:
            await _send_json_error(send, 403, "csrf_origin_mismatch", "Invalid request origin.")
            return

        csrf_cookie = cookies.get(self.csrf_cookie_name, "")
        csrf_header = raw_headers.get("x-csrf-token", "")
        if not csrf_cookie or not csrf_header or csrf_cookie != csrf_header:
            await _send_json_error(
                send, 403, "csrf_token_mismatch", "Missing or invalid CSRF token."
            )
            return

        await self.app(scope, receive, send)
