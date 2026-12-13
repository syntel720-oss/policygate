"""Abstract storage interfaces separating domain logic from local and AWS backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.auth.models import AuditEvent, CachedResponse, TenantRecord


@dataclass(frozen=True)
class QuotaTotals:
    """Current-month persisted quota counters for one tenant."""

    tenant_id: str
    month: str
    request_count: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    spend_usd: float = 0.0


class TenantStore(ABC):
    """Persistence contract for tenant definitions and Argon2id key hashes."""

    @abstractmethod
    async def create_tenant(self, tenant: TenantRecord) -> None:
        """Persist a new tenant; raise ValueError if tenant_id already exists."""

    @abstractmethod
    async def get_tenant(self, tenant_id: str) -> TenantRecord | None:
        """Return a TenantRecord or None if missing."""

    @abstractmethod
    async def ping(self) -> bool:
        """Health check for readiness probe."""


class QuotaStore(ABC):
    """Atomic monthly token and USD budget tracker per tenant."""

    @abstractmethod
    async def get_monthly_totals(self, tenant_id: str, month: str) -> QuotaTotals:
        """Return current-month totals for ``tenant_id``."""

    @abstractmethod
    async def record_usage(
        self,
        *,
        tenant_id: str,
        month: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        cache_hit: bool,
    ) -> QuotaTotals:
        """Atomically increment spend, tokens, and request counters."""

    @abstractmethod
    async def ping(self) -> bool:
        """Health check for readiness probe."""


class CacheStore(ABC):
    """Tenant-isolated prompt response cache with TTL semantics."""

    @abstractmethod
    async def get(self, cache_key: str) -> CachedResponse | None:
        """Return a non-expired CachedResponse or None."""

    @abstractmethod
    async def set(self, cache_key: str, entry: CachedResponse, ttl_seconds: int) -> None:
        """Store a cached response with an explicit TTL."""

    @abstractmethod
    async def ping(self) -> bool:
        """Health check for readiness probe."""


class AuditSink(ABC):
    """Immutable compliance and FinOps audit log sink."""

    @abstractmethod
    async def write_event(self, event: AuditEvent) -> str:
        """Persist an immutable AuditEvent and return its storage reference."""

    @abstractmethod
    async def ping(self) -> bool:
        """Health check for readiness probe."""


@dataclass
class StorageBundle:
    """Grouped storage dependencies injected into FastAPI app.state."""

    tenants: TenantStore
    quotas: QuotaStore
    cache: CacheStore
    audit: AuditSink

    async def check_ready(self) -> dict[str, bool]:
        """Verify connectivity across all configured backends."""
        return {
            "tenants": await self.tenants.ping(),
            "quotas": await self.quotas.ping(),
            "cache": await self.cache.ping(),
            "audit": await self.audit.ping(),
        }
