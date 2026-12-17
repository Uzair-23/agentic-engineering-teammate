from __future__ import annotations

import hmac

from fastapi import Header, Request

from runner.exceptions import SandboxError


class SandboxUnauthorizedError(SandboxError):
    """Raised when SANDBOX_API_TOKEN authentication fails."""

    error_code = "UNAUTHORIZED"
    http_status = 401


def _extract_token(authorization: str | None, x_sandbox_token: str | None) -> str | None:
    if authorization:
        scheme, _, value = authorization.partition(" ")
        if scheme.lower() == "bearer" and value.strip():
            return value.strip()
    if x_sandbox_token and x_sandbox_token.strip():
        return x_sandbox_token.strip()
    return None


async def require_sandbox_token(
    request: Request,
    authorization: str | None = Header(default=None),
    x_sandbox_token: str | None = Header(default=None),
) -> None:
    """FastAPI dependency enforcing constant-time SANDBOX_API_TOKEN verification."""
    expected: str = request.app.state.api_token
    provided = _extract_token(authorization, x_sandbox_token)
    if provided is None or not hmac.compare_digest(
        provided.encode("utf-8"),
        expected.encode("utf-8"),
    ):
        raise SandboxUnauthorizedError("Missing or invalid sandbox API token")
