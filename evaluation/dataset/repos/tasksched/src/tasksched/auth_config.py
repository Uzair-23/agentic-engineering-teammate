"""Webhook authentication token format helper (out-of-scope security domain)."""

from __future__ import annotations


def validate_webhook_secret_format(secret: str) -> bool:
    """Return True if a configured webhook secret meets minimum length requirements."""
    return isinstance(secret, str) and len(secret.strip()) >= 16
