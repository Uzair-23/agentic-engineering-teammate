from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

EVENT_DATA_MAX_BYTES = 4096

_DISALLOWED_DATA_KEYS: frozenset[str] = frozenset(
    {
        "prompt",
        "prompts",
        "system_prompt",
        "user_prompt",
        "messages",
        "completion",
        "completions",
        "raw_response",
        "file_content",
        "file_contents",
        "source_code",
        "diff",
        "patch",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "secret",
        "password",
        "private_key",
        "authorization",
        "cookie",
    }
)


def _strip_disallowed(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.strip().lower() in _DISALLOWED_DATA_KEYS:
                continue
            cleaned[key_str] = _strip_disallowed(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_disallowed(item) for item in value]
    return value


def _serialized_size_bytes(data: dict[str, Any]) -> int:
    return len(json.dumps(data, default=str, separators=(",", ":")).encode("utf-8"))


def sanitize_event_data(
    data: dict[str, Any] | None,
    *,
    max_bytes: int = EVENT_DATA_MAX_BYTES,
) -> dict[str, Any]:
    """Strip disallowed secret/content keys and bound serialized event data size."""
    if not data:
        return {}
    cleaned = _strip_disallowed(data)
    if not isinstance(cleaned, dict):
        return {}
    if _serialized_size_bytes(cleaned) <= max_bytes:
        return cleaned

    # Shrink oversized string values deterministically while preserving structure.
    bounded: dict[str, Any] = {}
    for key, value in cleaned.items():
        if isinstance(value, str) and len(value) > 256:
            bounded[key] = value[:253] + "..."
        elif isinstance(value, list) and len(value) > 10:
            bounded[key] = value[:10]
        else:
            bounded[key] = value
    if _serialized_size_bytes(bounded) <= max_bytes:
        bounded["_truncated"] = True
        if _serialized_size_bytes(bounded) <= max_bytes:
            return bounded

    # Last-resort compact summary if still over budget.
    minimal: dict[str, Any] = {"_truncated": True, "keys": sorted(cleaned.keys())[:20]}
    while _serialized_size_bytes(minimal) > max_bytes and minimal["keys"]:
        minimal["keys"].pop()
    return minimal


class EventEnvelope(BaseModel):
    """Versioned, secret-free event envelope for SSE streams and event APIs."""

    v: Literal[1] = 1
    seq: int = Field(ge=1)
    id: UUID
    task_id: UUID
    run_id: UUID
    type: str = Field(min_length=1, max_length=100)
    stage: str | None = None
    status: str | None = None
    ts: datetime
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("data", mode="before")
    @classmethod
    def _validate_and_clean_data(cls, value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("event data must be a JSON object")
        return sanitize_event_data(value)

    @field_validator("data")
    @classmethod
    def _enforce_size_cap(cls, value: dict[str, Any]) -> dict[str, Any]:
        if _serialized_size_bytes(value) > EVENT_DATA_MAX_BYTES:
            raise ValueError(f"event data exceeds {EVENT_DATA_MAX_BYTES} bytes")
        return value
