"""Schedule configuration validator."""

from __future__ import annotations

from typing import Any

_MAX_RETRIES_LIMIT = 5


def validate_schedule_config(config: dict[str, Any]) -> list[str]:
    """Validate a schedule configuration dict and return a list of error strings."""
    errors: list[str] = []

    name = config.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("name must be a non-empty string")

    cron_expr = config.get("cron")
    if not isinstance(cron_expr, str) or len(cron_expr.split()) != 5:
        errors.append("cron must be a 5-field expression")

    max_retries = config.get("max_retries", 0)
    if isinstance(max_retries, bool) or not isinstance(max_retries, int):
        errors.append("max_retries must be an integer")
    elif max_retries < 0 or max_retries > _MAX_RETRIES_LIMIT:
        errors.append(f"max_retries must be between 0 and {_MAX_RETRIES_LIMIT}")

    timeout_seconds = config.get("timeout_seconds", 30)
    # Bug (pre-03): accepts bool True/False as int (isinstance(True, int) is True)
    # and does not reject timeout_seconds <= 0.
    if not isinstance(timeout_seconds, int):
        errors.append("timeout_seconds must be a positive integer")

    return errors
