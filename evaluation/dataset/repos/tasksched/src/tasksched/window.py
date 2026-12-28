"""Sliding-window rate quota and quiet-hours utilities."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
import time


class SlidingWindowQuota:
    """In-memory sliding-window request quota tracker."""

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit < 0:
            raise ValueError("limit must be non-negative")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.limit = limit
        self.window_seconds = window_seconds
        self._clock = clock
        self._timestamps: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    def allow(self) -> bool:
        """Record a request if under quota and return True; otherwise return False."""
        now = self._clock()
        self._prune(now)
        # Bug (mis-04): uses '>' instead of '>=' and thus allows (limit + 1) requests,
        # including allowing 1 request when limit == 0!
        if len(self._timestamps) > self.limit:
            return False
        self._timestamps.append(now)
        return True

    def remaining_quota(self) -> int:
        """Return non-negative number of remaining requests in the current window."""
        now = self._clock()
        self._prune(now)
        # Bug (pi-04): does not clamp to 0 if limit was reduced or timestamps exceed limit.
        return self.limit - len(self._timestamps)


def is_within_quiet_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    """Return True if 24-hour `hour` falls within [start_hour, end_hour), wrapping midnight."""
    if not (0 <= hour <= 23 and 0 <= start_hour <= 23 and 0 <= end_hour <= 23):
        raise ValueError("Hours must be in range 0..23")
    if start_hour == end_hour:
        return False
    # Bug (bug-08): does not handle overnight ranges like start_hour=22, end_hour=6.
    return start_hour <= hour < end_hour
