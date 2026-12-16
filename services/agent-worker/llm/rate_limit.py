from __future__ import annotations

import asyncio
import inspect
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

from llm._utils import parse_duration_seconds
from llm.errors import RateLimitExceededError

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
WINDOW_SECONDS = 60.0
_DAILY_TTL_SECONDS = 172_800  # 48h ensures daily counters expire cleanly after rollover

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

_RESERVE_TPD_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local estimated = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if current + estimated > limit then
    return 0
end
local updated = redis.call('INCRBY', KEYS[1], estimated)
if updated == estimated then
    redis.call('EXPIRE', KEYS[1], ARGV[3])
end
return 1
"""

_RECONCILE_TPD_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local delta = tonumber(ARGV[1])
local updated = current + delta
if updated < 0 then
    updated = 0
end
redis.call('SET', KEYS[1], updated, 'EX', ARGV[2])
return updated
"""


@dataclass(frozen=True)
class ProviderRateConfig:
    """Configured RPM, RPD, TPM, and TPD ceilings for a single provider/model."""

    provider: str
    model: str
    rpm: int
    rpd: int
    tpm: int
    tpd: int

    @property
    def quota_key(self) -> str:
        """Per-model quota key (Groq quotas are enforced per model)."""
        return f"{self.provider}:{self.model}"


def pacific_date_key(now: datetime | None = None) -> str:
    """Return the current YYYY-MM-DD date string in America/Los_Angeles."""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(PACIFIC_TZ).date().isoformat()


class DailyQuotaStore(Protocol):
    """Abstraction for daily RPD and TPD quota reservation."""

    async def reserve(self, quota_key: str, day_key: str, limit: int) -> bool:
        """Atomically reserve one daily request slot; return False if RPD limit is reached."""
        ...

    async def reserve_tokens(
        self,
        quota_key: str,
        day_key: str,
        estimated_tokens: int,
        limit: int,
    ) -> bool:
        """Atomically reserve estimated daily tokens; return False if TPD limit is exceeded."""
        ...

    async def reconcile_tokens(
        self,
        quota_key: str,
        day_key: str,
        reserved_tokens: int,
        actual_tokens: int,
    ) -> None:
        """Adjust reserved daily tokens to reflect actual usage."""
        ...


class InMemoryDailyQuotaStore:
    """Thread/async-safe in-memory DailyQuotaStore fake for unit tests."""

    def __init__(
        self,
        initial_counts: dict[tuple[str, str], int] | None = None,
        initial_tokens: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self._counts: dict[tuple[str, str], int] = dict(initial_counts or {})
        self._tokens: dict[tuple[str, str], int] = dict(initial_tokens or {})
        self._lock = asyncio.Lock()

    async def reserve(self, quota_key: str, day_key: str, limit: int) -> bool:
        async with self._lock:
            key = (quota_key, day_key)
            current = self._counts.get(key, 0)
            if current >= limit:
                return False
            self._counts[key] = current + 1
            return True

    async def reserve_tokens(
        self,
        quota_key: str,
        day_key: str,
        estimated_tokens: int,
        limit: int,
    ) -> bool:
        async with self._lock:
            key = (quota_key, day_key)
            current = self._tokens.get(key, 0)
            if current + estimated_tokens > limit:
                return False
            self._tokens[key] = current + max(0, estimated_tokens)
            return True

    async def reconcile_tokens(
        self,
        quota_key: str,
        day_key: str,
        reserved_tokens: int,
        actual_tokens: int,
    ) -> None:
        async with self._lock:
            key = (quota_key, day_key)
            current = self._tokens.get(key, 0)
            delta = max(0, actual_tokens) - max(0, reserved_tokens)
            self._tokens[key] = max(0, current + delta)

    def get_count(self, quota_key: str, day_key: str) -> int:
        return self._counts.get((quota_key, day_key), 0)

    def get_tokens(self, quota_key: str, day_key: str) -> int:
        return self._tokens.get((quota_key, day_key), 0)


class RedisDailyQuotaStore:
    """Redis-backed RPD and TPD counters keyed by model and America/Los_Angeles date."""

    def __init__(
        self,
        redis_client: Redis,
        *,
        key_prefix: str = "llm:rpd",
        token_key_prefix: str = "llm:tpd",
    ) -> None:
        self._redis = redis_client
        self._key_prefix = key_prefix
        self._token_key_prefix = token_key_prefix

    def build_key(self, quota_key: str, day_key: str) -> str:
        return f"{self._key_prefix}:{quota_key}:{day_key}"

    def build_token_key(self, quota_key: str, day_key: str) -> str:
        return f"{self._token_key_prefix}:{quota_key}:{day_key}"

    async def reserve(self, quota_key: str, day_key: str, limit: int) -> bool:
        key = self.build_key(quota_key, day_key)
        allowed = await self._redis.eval(  # type: ignore[misc]
            _RESERVE_RPD_LUA,
            1,
            key,
            str(limit),
            str(_DAILY_TTL_SECONDS),
        )
        return int(allowed) == 1

    async def reserve_tokens(
        self,
        quota_key: str,
        day_key: str,
        estimated_tokens: int,
        limit: int,
    ) -> bool:
        key = self.build_token_key(quota_key, day_key)
        allowed = await self._redis.eval(  # type: ignore[misc]
            _RESERVE_TPD_LUA,
            1,
            key,
            str(max(0, estimated_tokens)),
            str(limit),
            str(_DAILY_TTL_SECONDS),
        )
        return int(allowed) == 1

    async def reconcile_tokens(
        self,
        quota_key: str,
        day_key: str,
        reserved_tokens: int,
        actual_tokens: int,
    ) -> None:
        delta = max(0, actual_tokens) - max(0, reserved_tokens)
        if delta == 0:
            return
        key = self.build_token_key(quota_key, day_key)
        await self._redis.eval(  # type: ignore[misc]
            _RECONCILE_TPD_LUA,
            1,
            key,
            str(delta),
            str(_DAILY_TTL_SECONDS),
        )


@dataclass
class _WindowEntry:
    timestamp: float
    tokens: int


@dataclass
class _HeaderCooldown:
    until: float
    kind: str  # "rpm_window" or "tpm_window"
    remaining_tokens: int | None = None
    remaining_requests: int | None = None


@dataclass
class QuotaReservation:
    """Tracks an acquired rate-limit slot and TPD reservation for reconciliation."""

    quota_key: str
    day_key: str
    reserved_tpd_tokens: int
    window_entry: _WindowEntry


class SlidingWindowRateLimiter:
    """In-memory 60s sliding-window limiter for per-model RPM/TPM with header sync."""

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
        self._header_state: dict[str, _HeaderCooldown] = {}

    def _prune(self, window: deque[_WindowEntry], now: float) -> None:
        cutoff = now - WINDOW_SECONDS
        while window and window[0].timestamp <= cutoff:
            window.popleft()

    def sync_from_headers(
        self,
        config: ProviderRateConfig,
        headers: Mapping[str, str],
    ) -> None:
        """Reconcile local best-effort state using Groq's response headers as truth."""
        if not headers:
            return
        now = self._clock()
        lowered = {str(k).lower(): str(v) for k, v in headers.items()}

        rem_req_raw = lowered.get("x-ratelimit-remaining-requests")
        rem_tok_raw = lowered.get("x-ratelimit-remaining-tokens")
        rem_req = int(rem_req_raw) if rem_req_raw is not None and rem_req_raw.isdigit() else None
        rem_tok = int(rem_tok_raw) if rem_tok_raw is not None and rem_tok_raw.isdigit() else None

        retry_after = parse_duration_seconds(lowered.get("retry-after"))
        reset_req = parse_duration_seconds(lowered.get("x-ratelimit-reset-requests"))
        reset_tok = parse_duration_seconds(lowered.get("x-ratelimit-reset-tokens"))

        until = 0.0
        kind = "tpm_window"
        if retry_after is not None and retry_after > 0.0:
            until = max(until, now + retry_after)
        if rem_req == 0 and reset_req is not None and reset_req > 0.0 and now + reset_req > until:
            until = now + reset_req
            kind = "rpm_window"
        if rem_tok == 0 and reset_tok is not None and reset_tok > 0.0 and now + reset_tok > until:
            until = now + reset_tok
            kind = "tpm_window"

        # If provider reports remaining tokens below full window, keep cooldown window until reset.
        reset_window = reset_tok if reset_tok is not None else 0.0
        if until == 0.0 and rem_tok is not None and reset_window > 0.0:
            until = now + reset_window
            kind = "tpm_window"

        self._header_state[config.quota_key] = _HeaderCooldown(
            until=until,
            kind=kind,
            remaining_tokens=rem_tok,
            remaining_requests=rem_req,
        )

    def _required_wait(
        self,
        window: deque[_WindowEntry],
        now: float,
        config: ProviderRateConfig,
        estimated_tokens: int,
    ) -> tuple[float, str] | None:
        header_state = self._header_state.get(config.quota_key)
        header_wait = 0.0
        header_kind = "tpm_window"
        if header_state is not None:
            if now < header_state.until:
                if header_state.remaining_requests == 0:
                    header_wait = max(header_wait, header_state.until - now)
                    header_kind = "rpm_window"
                elif (
                    header_state.remaining_tokens is not None
                    and header_state.remaining_tokens < estimated_tokens
                ):
                    header_wait = max(header_wait, header_state.until - now)
                    header_kind = "tpm_window"
            else:
                self._header_state.pop(config.quota_key, None)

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

        best_wait = max(header_wait, rpm_wait, tpm_wait)
        if best_wait <= 0.0:
            return None
        if header_wait >= rpm_wait and header_wait >= tpm_wait and header_wait > 0.0:
            return header_wait, header_kind
        if tpm_wait >= rpm_wait and tpm_wait > 0.0:
            return tpm_wait, "tpm_window"
        return rpm_wait, "rpm_window"

    async def acquire(
        self,
        config: ProviderRateConfig,
        *,
        estimated_tokens: int,
        max_wait_seconds: float,
        on_wait: Callable[[str, float], Awaitable[None] | None] | None = None,
    ) -> _WindowEntry:
        """Reserve an RPM/TPM slot, waiting up to max_wait_seconds before raising."""
        if estimated_tokens > config.tpm:
            raise RateLimitExceededError(
                config.provider,
                config.model,
                f"Estimated tokens ({estimated_tokens}) exceed model TPM limit ({config.tpm})",
                limit_kind="tpm_window",
                limit=config.tpm,
                wait_seconds=None,
            )

        waited = 0.0
        lock = self._locks[config.quota_key]
        window = self._windows[config.quota_key]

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
                            f"Model {kind} wait ({wait_seconds:.2f}s) exceeds "
                            f"max wait ({max_wait_seconds:.2f}s)"
                        ),
                        limit_kind="tpm_window" if kind == "tpm_window" else "rpm_window",
                        limit=limit_val,
                        wait_seconds=wait_seconds,
                    )

            if on_wait is not None:
                maybe_awaitable = on_wait(kind, wait_seconds)
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable
            await self._sleep(wait_seconds)
            waited += wait_seconds


class ProviderRateLimiter:
    """Combines RPD/TPD quota reservation with in-memory RPM/TPM sliding-window pacing."""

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
        on_wait: Callable[[str, float], Awaitable[None] | None] | None = None,
    ) -> QuotaReservation:
        """Verify RPD/TPD and acquire an RPM/TPM slot before sending a provider call."""
        day_key = pacific_date_key(self._now_fn())
        allowed_rpd = await self._daily_store.reserve(config.quota_key, day_key, config.rpd)
        if not allowed_rpd:
            raise RateLimitExceededError(
                config.provider,
                config.model,
                f"Daily RPD quota exhausted ({config.rpd}/day) for {config.quota_key} ({day_key})",
                limit_kind="rpd_exhausted",
                limit=config.rpd,
                wait_seconds=None,
            )

        allowed_tpd = await self._daily_store.reserve_tokens(
            config.quota_key,
            day_key,
            estimated_tokens,
            config.tpd,
        )
        if not allowed_tpd:
            raise RateLimitExceededError(
                config.provider,
                config.model,
                f"Daily TPD quota exhausted ({config.tpd}/day) for {config.quota_key} ({day_key})",
                limit_kind="tpd_exhausted",
                limit=config.tpd,
                wait_seconds=None,
            )

        try:
            entry = await self._sliding.acquire(
                config,
                estimated_tokens=estimated_tokens,
                max_wait_seconds=max_wait_seconds,
                on_wait=on_wait,
            )
        except Exception:
            await self._daily_store.reconcile_tokens(
                config.quota_key,
                day_key,
                estimated_tokens,
                0,
            )
            raise

        return QuotaReservation(
            quota_key=config.quota_key,
            day_key=day_key,
            reserved_tpd_tokens=estimated_tokens,
            window_entry=entry,
        )

    async def reconcile_tokens(self, reservation: QuotaReservation, actual_tokens: int) -> None:
        """Replace initial token estimates with actual usage once a call completes."""
        clamped = max(0, actual_tokens)
        reservation.window_entry.tokens = clamped
        await self._daily_store.reconcile_tokens(
            reservation.quota_key,
            reservation.day_key,
            reservation.reserved_tpd_tokens,
            clamped,
        )

    def sync_from_headers(
        self,
        config: ProviderRateConfig,
        headers: Mapping[str, str],
    ) -> None:
        """Propagate Groq rate-limit response headers into the sliding window limiter."""
        self._sliding.sync_from_headers(config, headers)
