"""Per-tenant token-bucket rate limiter returning Retry-After and remaining quota."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitDecision:
    """Result of evaluating a tenant's token bucket."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


@dataclass
class _Bucket:
    tokens: float
    last_refill: float
    capacity: float


class TokenBucketLimiter:
    """Async-safe per-tenant token bucket rate limiter (requests per minute)."""

    def __init__(self) -> None:
        self._buckets: dict[str, _Bucket] = {}
        self._lock = asyncio.Lock()

    async def check(self, tenant_id: str, rpm_limit: int) -> RateLimitDecision:
        """Consume 1 token for ``tenant_id`` or reject with Retry-After seconds."""
        capacity = float(max(1, rpm_limit))
        refill_per_sec = capacity / 60.0
        now = time.monotonic()

        async with self._lock:
            bucket = self._buckets.get(tenant_id)
            if bucket is None:
                bucket = _Bucket(tokens=capacity, last_refill=now, capacity=capacity)
                self._buckets[tenant_id] = bucket
            else:
                elapsed = max(0.0, now - bucket.last_refill)
                bucket.capacity = capacity
                bucket.tokens = min(capacity, bucket.tokens + elapsed * refill_per_sec)
                bucket.last_refill = now

            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return RateLimitDecision(
                    allowed=True,
                    limit=rpm_limit,
                    remaining=max(0, int(bucket.tokens)),
                    retry_after_seconds=0,
                )

            deficit = 1.0 - bucket.tokens
            retry_after = max(1, math.ceil(deficit / refill_per_sec))
            return RateLimitDecision(
                allowed=False,
                limit=rpm_limit,
                remaining=0,
                retry_after_seconds=retry_after,
            )

    async def reset(self, tenant_id: str | None = None) -> None:
        """Clear bucket state (used in tests or administrative resets)."""
        async with self._lock:
            if tenant_id is None:
                self._buckets.clear()
            else:
                self._buckets.pop(tenant_id, None)
