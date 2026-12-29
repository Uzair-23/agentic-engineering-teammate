from __future__ import annotations

from fastapi import HTTPException, Request, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings


def resolve_client_ip(request: Request, trusted_proxy_ips: list[str]) -> str:
    """Resolve client IP, trusting forwarded headers only from configured proxies."""
    peer_ip = request.client.host if request.client is not None else "unknown"
    trusted = {ip.strip() for ip in trusted_proxy_ips if ip.strip()}
    if peer_ip in trusted:
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            first_hop = forwarded_for.split(",")[0].strip()
            if first_hop:
                return first_hop
        real_ip = request.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            return real_ip.strip()
    return peer_ip


async def enforce_rate_limit(
    redis: Redis,
    *,
    bucket: str,
    subject: str,
    limit: int,
    window_seconds: int = 60,
    enabled: bool = True,
) -> None:
    """Enforce a fixed-window Redis rate limit and raise 429 with Retry-After."""
    if not enabled or not hasattr(redis, "incr"):
        return
    key = f"rl:{bucket}:{subject}"
    try:
        count = int(await redis.incr(key))
        if count == 1:
            await redis.expire(key, window_seconds)
        if count > limit:
            ttl = int(await redis.ttl(key))
            retry_after = max(1, ttl if ttl > 0 else window_seconds)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "code": "rate_limit_exceeded",
                    "message": "Rate limit exceeded. Please retry later.",
                },
                headers={"Retry-After": str(retry_after)},
            )
    except HTTPException:
        raise
    except (RedisError, TimeoutError, ConnectionError, OSError):
        return


async def enforce_general_rate_limit(
    request: Request,
    redis: Redis,
    settings: Settings,
    *,
    user_id: str | None = None,
) -> None:
    """Apply general per-IP and (if authenticated) per-user rate limits."""
    client_ip = resolve_client_ip(request, settings.TRUSTED_PROXY_IPS)
    await enforce_rate_limit(
        redis,
        bucket="general:ip",
        subject=client_ip,
        limit=settings.RATE_LIMIT_GENERAL_PER_MINUTE,
        enabled=settings.RATE_LIMIT_ENABLED,
    )
    if user_id is not None:
        await enforce_rate_limit(
            redis,
            bucket="general:user",
            subject=user_id,
            limit=settings.RATE_LIMIT_GENERAL_PER_MINUTE,
            enabled=settings.RATE_LIMIT_ENABLED,
        )
