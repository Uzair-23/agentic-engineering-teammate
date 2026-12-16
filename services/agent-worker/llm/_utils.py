from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ValidationError

from llm.base import LLMUsage
from llm.errors import PermanentErrorCategory, StructuredOutputError

_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry[-_\s]?(?:after|in)[:=\s]+([0-9]+(?:\.[0-9]+)?(?:ms|s|m|h)?)",
    re.IGNORECASE,
)


def strip_json_fences(raw_text: str) -> str:
    """Remove optional Markdown code fences around JSON output."""
    stripped = raw_text.strip()
    match = _FENCE_RE.match(stripped)
    return match.group(1).strip() if match else stripped


def parse_duration_seconds(raw: str | None) -> float | None:
    """Parse durations like '12', '12.5s', '500ms', or '1m5.5s' into seconds."""
    if not raw:
        return None
    text = raw.strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    total = 0.0
    matched = False
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)(ms|s|m|h)", text):
        matched = True
        val = float(amount)
        if unit == "ms":
            total += val / 1000.0
        elif unit == "s":
            total += val
        elif unit == "m":
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    return total if matched else None


def extract_retry_after(exc: Exception) -> float | None:
    """Extract Retry-After seconds from an SDK exception's response headers or text."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None and hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                parsed = parse_duration_seconds(str(value))
                if parsed is not None:
                    return parsed
    match = _RETRY_AFTER_TEXT_RE.search(str(exc))
    if match:
        return parse_duration_seconds(match.group(1))
    return None


def extract_ratelimit_remaining(headers: Any) -> dict[str, str]:
    """Extract lowercase x-ratelimit-remaining-* headers when present."""
    if headers is None or not hasattr(headers, "items"):
        return {}
    remaining: dict[str, str] = {}
    for key, value in headers.items():
        lowered = str(key).lower()
        if lowered.startswith("x-ratelimit-remaining-"):
            remaining[lowered] = str(value)
    return remaining


def extract_ratelimit_headers(headers: Any) -> dict[str, str]:
    """Extract lowercase x-ratelimit-* and retry-after headers when present."""
    if headers is None or not hasattr(headers, "items"):
        return {}
    collected: dict[str, str] = {}
    for key, value in headers.items():
        lowered = str(key).lower()
        if lowered.startswith("x-ratelimit-") or lowered == "retry-after":
            collected[lowered] = str(value)
    return collected


def _enforce_strict_schema_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_enforce_strict_schema_node(item) for item in node]
    if not isinstance(node, dict):
        return node

    updated: dict[str, Any] = {k: _enforce_strict_schema_node(v) for k, v in node.items()}
    if updated.get("type") == "object" or "properties" in updated:
        updated["additionalProperties"] = False
        props = updated.get("properties")
        if isinstance(props, dict):
            updated["required"] = list(props.keys())
    return updated


def build_strict_json_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """Convert a Pydantic model JSON schema into a strict-mode-compatible dict."""
    raw = schema.model_json_schema()
    result = _enforce_strict_schema_node(raw)
    return dict(result)


def sanitize_error_detail(exc: Exception, secret: str) -> str:
    """Format a concise exception summary while scrubbing any configured API key."""
    detail = f"{type(exc).__name__}: {exc}"
    if secret:
        detail = detail.replace(secret, "[REDACTED]")
    return detail[:300]


def classify_permanent_category(status_code: int | None, detail: str) -> PermanentErrorCategory:
    """Classify non-retryable 4xx provider errors into stable categories."""
    lowered = detail.lower()
    if status_code in {401, 403} or "api key" in lowered or "permission" in lowered:
        return "auth"
    if status_code == 404 or (
        "model" in lowered and ("not found" in lowered or "unsupported" in lowered)
    ):
        return "unsupported_model"
    if status_code in {400, 413} or "invalid" in lowered:
        return "invalid_request"
    return "other"


def parse_structured_output(
    *,
    provider: str,
    model: str,
    raw_text: str,
    schema: type[BaseModel],
    usage: LLMUsage | None = None,
) -> BaseModel:
    """Validate model JSON output locally against the requested Pydantic schema."""
    cleaned = strip_json_fences(raw_text)
    if not cleaned:
        raise StructuredOutputError(
            provider,
            model,
            f"Model returned empty output for {schema.__name__}",
            raw_length=len(raw_text),
            usage=usage,
        )
    try:
        return schema.model_validate_json(cleaned)
    except ValidationError as exc:
        raise StructuredOutputError(
            provider,
            model,
            f"Output failed {schema.__name__} schema validation ({exc.error_count()} errors)",
            raw_length=len(raw_text),
            usage=usage,
        ) from exc
