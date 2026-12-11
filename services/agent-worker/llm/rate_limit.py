from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

from llm.errors import RateLimitExceededError

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
WINDOW_SECONDS = 60.0
_RPD_TTL_SECONDS = 172_800  # 48h ensures Pacific-day counters expire cleanly after rollover

_RESERVE_RPD_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local limit = tonumber(ARGV[1])
if current >= limit then
    return 0
end
local updated = redis.call('INCR', KEYS[1])
if updated == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 1
"""


@dataclass(frozen=True)
class ProviderRateConfig:
    """Configured RPM, RPD, and TPM ceilings for a single provider."""

    provider: str
    model: str
    rpm: int
    rpd: int
    tpm: int


def pacific_date_key(now: datetime | None = None) -> str:
    """Return the current YYYY-MM-DD date string in America/Los_Angeles."""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(PACIFIC_TZ).date().isoformat()


class DailyQuotaStore(Protocol):
    """Abstraction for daily request-per-day (RPD) quota reservation."""

    async def reserve(self, provider: str, day_key: str, limit: int) -> bool:
        """Atomically reserve one daily slot; return False if limit is reached."""
        ...


class InMemoryDailyQuotaStore:
    """Thread/async-safe in-memory DailyQuotaStore fake for unit tests."""

    def __init__(self, initial_counts: dict[tuple[str, str], int] | None = None) -> None:
        self._counts: dict[tuple[str, str], int] = dict(initial_counts or {})
        self._lock = asyncio.Lock()

    async def reserve(self, provider: str, day_key: str, limit: int) -> bool:
        async with self._lock:
            key = (provider, day_key)
            current = self._counts.get(key, 0)
            if current >= limit:
                return False
            self._counts[key] = current + 1
            return True

    def get_count(self, provider: str, day_key: str) -> int:
        return self._counts.get((provider, day_key), 0)


class RedisDailyQuotaStore:
    """Redis-backed RPD counter keyed by provider and America/Los_Angeles date."""

    def __init__(self, redis_client: Redis, *, key_prefix: str = "llm:rpd") -> None:
        self._redis = redis_client
        self._key_prefix = key_prefix

    def build_key(self, provider: str, day_key: str) -> str:
        return f"{self._key_prefix}:{provider}:{day_key}"

    async def reserve(self, provider: str, day_key: str, limit: int) -> bool:
        key = self.build_key(provider, day_key)
        allowed = await self._redis.eval(  # type: ignore[misc]
            _RESERVE_RPD_LUA,
            1,
            key,
            str(limit),
            str(_RPD_TTL_SECONDS),
        )
        return int(allowed) == 1


@dataclass
class _WindowEntry:
    timestamp: float
    tokens: int


class SlidingWindowRateLimiter:
    """In-memory 60s sliding-window limiter for provider RPM and TPM."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._clock = clock if clock is not None else time.monotonic
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._windows: dict[str, deque[_WindowEntry]] = defaultdict(deque)
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _prune(self, window: deque[_WindowEntry], now: float) -> None:
        cutoff = now - WINDOW_SECONDS
        while window and window[0].timestamp <= cutoff:
            window.popleft()

    def _required_wait(
        self,
        window: deque[_WindowEntry],
        now: float,
        config: ProviderRateConfig,
        estimated_tokens: int,
    ) -> tuple[float, str] | None:
        rpm_wait = 0.0
        if len(window) >= config.rpm:
            rpm_wait = max(0.0, (window[0].timestamp + WINDOW_SECONDS) - now)

        tpm_wait = 0.0
        used_tokens = sum(entry.tokens for entry in window)
        if used_tokens + estimated_tokens > config.tpm:
            needed = (used_tokens + estimated_tokens) - config.tpm
            freed = 0
            for entry in window:
                freed += entry.tokens
                if freed >= needed:
                    tpm_wait = max(0.0, (entry.timestamp + WINDOW_SECONDS) - now)
                    break

        if rpm_wait <= 0.0 and tpm_wait <= 0.0:
            return None
        if tpm_wait >= rpm_wait and tpm_wait > 0.0:
            return tpm_wait, "tpm_window"
        return rpm_wait, "rpm_window"

    async def acquire(
        self,
        config: ProviderRateConfig,
        *,
        estimated_tokens: int,
        max_wait_seconds: float,
    ) -> _WindowEntry:
        """Reserve an RPM/TPM slot, waiting up to max_wait_seconds before raising."""
        if estimated_tokens > config.tpm:
            raise RateLimitExceededError(
                config.provider,
                config.model,
                f"Estimated tokens ({estimated_tokens}) exceed provider TPM limit ({config.tpm})",
                limit_kind="tpm_window",
                limit=config.tpm,
                wait_seconds=None,
            )

        waited = 0.0
        lock = self._locks[config.provider]
        window = self._windows[config.provider]

        while True:
            async with lock:
                now = self._clock()
                self._prune(window, now)
                wait_info = self._required_wait(window, now, config, estimated_tokens)
                if wait_info is None:
                    entry = _WindowEntry(timestamp=now, tokens=estimated_tokens)
                    window.append(entry)
                    return entry

                wait_seconds, kind = wait_info
                if waited + wait_seconds > max_wait_seconds:
                    limit_val = config.tpm if kind == "tpm_window" else config.rpm
                    raise RateLimitExceededError(
                        config.provider,
                        config.model,
                        (
                            f"Provider {kind} wait ({wait_seconds:.2f}s) exceeds "
                            f"max wait ({max_wait_seconds:.2f}s)"
                        ),
                        limit_kind="tpm_window" if kind == "tpm_window" else "rpm_window",
                        limit=limit_val,
                        wait_seconds=wait_seconds,
                    )

            await self._sleep(wait_seconds)
            waited += wait_seconds


class ProviderRateLimiter:
    """Combines RPD quota reservation with in-memory RPM/TPM sliding-window pacing."""

    def __init__(
        self,
        daily_quota_store: DailyQuotaStore,
        *,
        sliding_limiter: SlidingWindowRateLimiter | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._daily_store = daily_quota_store
        self._sliding = (
            sliding_limiter if sliding_limiter is not None else SlidingWindowRateLimiter()
        )
        self._now_fn = now_fn if now_fn is not None else (lambda: datetime.now(UTC))

    async def acquire(
        self,
        config: ProviderRateConfig,
        *,
        estimated_tokens: int,
        max_wait_seconds: float,
    ) -> _WindowEntry:
        """Verify RPD and acquire an RPM/TPM slot before sending a provider call."""
        day_key = pacific_date_key(self._now_fn())
        allowed = await self._daily_store.reserve(config.provider, day_key, config.rpd)
        if not allowed:
            raise RateLimitExceededError(
                config.provider,
                config.model,
                f"Daily RPD quota exhausted ({config.rpd}/day) for {day_key} America/Los_Angeles",
                limit_kind="rpd_exhausted",
                limit=config.rpd,
                wait_seconds=None,
            )
        return await self._sliding.acquire(
            config,
            estimated_tokens=estimated_tokens,
            max_wait_seconds=max_wait_seconds,
        )

    @staticmethod
    def reconcile_tokens(entry: _WindowEntry, actual_tokens: int) -> None:
        """Replace initial token estimate with actual usage once call completes."""
        entry.tokens = max(0, actual_tokens)
