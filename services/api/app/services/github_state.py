from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from uuid import UUID

from pydantic import SecretStr
from redis.asyncio import Redis

INSTALL_STATE_TTL_SECONDS = 600
_CLOCK_SKEW_SECONDS = 60
_REDIS_KEY_PREFIX = "github:install_state:"


class InvalidInstallStateError(ValueError):
    """Raised when a GitHub App install state token is invalid, expired, or reused."""


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded:
        raise InvalidInstallStateError("Empty state segment")
    padding = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(encoded + padding)
    except (binascii.Error, ValueError) as exc:
        raise InvalidInstallStateError("Malformed base64url state") from exc


def _sign_payload(payload_b64: str, secret: SecretStr) -> bytes:
    key = secret.get_secret_value().encode("utf-8")
    return hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()


def _state_redis_key(nonce: str) -> str:
    return f"{_REDIS_KEY_PREFIX}{nonce}"


async def issue_install_state(
    redis_client: Redis,
    secret: SecretStr,
    user_id: UUID,
    *,
    now: int | None = None,
    ttl_seconds: int = INSTALL_STATE_TTL_SECONDS,
) -> str:
    """Create an HMAC-SHA256 signed state token and persist its single-use nonce in Redis."""
    issued_at = int(time.time()) if now is None else now
    expires_at = issued_at + ttl_seconds
    nonce = secrets.token_urlsafe(24)

    payload = {
        "uid": str(user_id),
        "nonce": nonce,
        "iat": issued_at,
        "exp": expires_at,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    signature_b64 = _b64url_encode(_sign_payload(payload_b64, secret))

    await redis_client.set(_state_redis_key(nonce), str(user_id), ex=ttl_seconds)
    return f"{payload_b64}.{signature_b64}"


async def consume_install_state(
    redis_client: Redis,
    secret: SecretStr,
    state: str,
    *,
    now: int | None = None,
) -> UUID:
    """Validate an HMAC-SHA256 install state token and atomically consume its nonce in Redis."""
    if not state or "." not in state:
        raise InvalidInstallStateError("Malformed state token")

    parts = state.split(".")
    if len(parts) != 2:
        raise InvalidInstallStateError("Malformed state token")
    payload_b64, sig_b64 = parts

    try:
        payload_b64.encode("ascii")
    except UnicodeEncodeError as exc:
        raise InvalidInstallStateError("Malformed state token") from exc

    actual_sig = _b64url_decode(sig_b64)
    expected_sig = _sign_payload(payload_b64, secret)
    if not hmac.compare_digest(actual_sig, expected_sig):
        raise InvalidInstallStateError("Invalid state signature")

    try:
        decoded = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidInstallStateError("Invalid state payload") from exc

    if not isinstance(decoded, dict):
        raise InvalidInstallStateError("Invalid state payload")

    raw_uid = decoded.get("uid")
    nonce = decoded.get("nonce")
    iat = decoded.get("iat")
    exp = decoded.get("exp")

    if (
        not isinstance(raw_uid, str)
        or not isinstance(nonce, str)
        or not nonce
        or not isinstance(iat, int)
        or isinstance(iat, bool)
        or not isinstance(exp, int)
        or isinstance(exp, bool)
    ):
        raise InvalidInstallStateError("Invalid state claims")

    try:
        user_id = UUID(raw_uid)
    except ValueError as exc:
        raise InvalidInstallStateError("Invalid user identifier in state") from exc

    current_ts = int(time.time()) if now is None else now
    if exp < iat or (exp - iat) > INSTALL_STATE_TTL_SECONDS:
        raise InvalidInstallStateError("Invalid state lifetime")
    if iat > current_ts + _CLOCK_SKEW_SECONDS:
        raise InvalidInstallStateError("State issued in the future")
    if current_ts > exp:
        raise InvalidInstallStateError("State token has expired")

    stored_uid = await redis_client.getdel(_state_redis_key(nonce))
    if stored_uid is None:
        raise InvalidInstallStateError("State token has expired or already been used")

    stored_text = stored_uid.decode("utf-8") if isinstance(stored_uid, bytes) else str(stored_uid)
    if stored_text != str(user_id):
        raise InvalidInstallStateError("State user binding mismatch")

    return user_id
