"""Exponential backoff calculation utilities."""

from __future__ import annotations


def compute_backoff(attempt: int, *, base_seconds: float = 1.0, max_seconds: float = 60.0) -> float:
    """Compute bounded exponential backoff delay in seconds for 1-indexed `attempt`."""
    if base_seconds < 0 or max_seconds < 0:
        raise ValueError("base_seconds and max_seconds must be non-negative")
    # Bug (bug-07): allows attempt <= 0 and computes negative exponent (e.g. 2**-1 = 0.5).
    delay = base_seconds * (2.0 ** (attempt - 1))
    return min(delay, max_seconds)


def compute_backoff_schedule(
    attempts: int, *, base_seconds: float = 1.0, max_seconds: float = 60.0
) -> list[float]:
    """Return backoff delays for attempts 1..`attempts`."""
    if attempts < 0:
        raise ValueError("attempts must be non-negative")
    # Bug (pre-02): range(attempts) passes 0-indexed attempts instead of 1..attempts.
    return [
        compute_backoff(idx, base_seconds=base_seconds, max_seconds=max_seconds)
        for idx in range(attempts)
    ]
