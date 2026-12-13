"""Local development and CI storage implementations (SQLite, Redis/in-memory TTL, JSONL)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.auth.models import AuditEvent, CachedResponse, Role, TenantRecord
from app.storage.interfaces import AuditSink, CacheStore, QuotaStore, QuotaTotals, TenantStore


class _SQLiteBase:
    """Thread/async-safe SQLite helper with WAL mode enabled."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=10000;")
        self._lock = asyncio.Lock()
        for attempt in range(5):
            try:
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._init_schema()
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tenants (
                tenant_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                api_key_hash TEXT NOT NULL,
                api_key_prefix TEXT NOT NULL,
                role TEXT NOT NULL,
                rpm_limit INTEGER NOT NULL,
                monthly_budget_usd REAL NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS monthly_quotas (
                tenant_id TEXT NOT NULL,
                month TEXT NOT NULL,
                request_count INTEGER NOT NULL DEFAULT 0,
                cache_hits INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                spend_usd REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (tenant_id, month)
            );
            """
        )
        self._conn.commit()


class SQLiteTenantStore(_SQLiteBase, TenantStore):
    """SQLite-backed TenantStore for local development and CI."""

    async def create_tenant(self, tenant: TenantRecord) -> None:
        async with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO tenants (
                        tenant_id, name, api_key_hash, api_key_prefix, role,
                        rpm_limit, monthly_budget_usd, active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant.tenant_id,
                        tenant.name,
                        tenant.api_key_hash,
                        tenant.api_key_prefix,
                        tenant.role.value,
                        tenant.rpm_limit,
                        tenant.monthly_budget_usd,
                        1 if tenant.active else 0,
                        tenant.created_at.isoformat(),
                    ),
                )
                self._conn.commit()
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"Tenant '{tenant.tenant_id}' already exists") from exc

    async def get_tenant(self, tenant_id: str) -> TenantRecord | None:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tenants WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
            if row is None:
                return None
            return TenantRecord(
                tenant_id=str(row["tenant_id"]),
                name=str(row["name"]),
                api_key_hash=str(row["api_key_hash"]),
                api_key_prefix=str(row["api_key_prefix"]),
                role=Role(str(row["role"])),
                rpm_limit=int(row["rpm_limit"]),
                monthly_budget_usd=float(row["monthly_budget_usd"]),
                active=bool(row["active"]),
                created_at=datetime.fromisoformat(str(row["created_at"])),
            )

    async def ping(self) -> bool:
        async with self._lock:
            row = self._conn.execute("SELECT 1").fetchone()
            return row is not None


class SQLiteQuotaStore(_SQLiteBase, QuotaStore):
    """Atomic monthly quota accounting backed by SQLite."""

    async def get_monthly_totals(self, tenant_id: str, month: str) -> QuotaTotals:
        async with self._lock:
            row = self._conn.execute(
                "SELECT * FROM monthly_quotas WHERE tenant_id = ? AND month = ?",
                (tenant_id, month),
            ).fetchone()
            if row is None:
                return QuotaTotals(tenant_id=tenant_id, month=month)
            return QuotaTotals(
                tenant_id=tenant_id,
                month=month,
                request_count=int(row["request_count"]),
                cache_hits=int(row["cache_hits"]),
                prompt_tokens=int(row["prompt_tokens"]),
                completion_tokens=int(row["completion_tokens"]),
                spend_usd=round(float(row["spend_usd"]), 8),
            )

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
        async with self._lock:
            self._conn.execute(
                """
                INSERT INTO monthly_quotas (
                    tenant_id, month, request_count, cache_hits,
                    prompt_tokens, completion_tokens, spend_usd
                ) VALUES (?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, month) DO UPDATE SET
                    request_count = request_count + 1,
                    cache_hits = cache_hits + excluded.cache_hits,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    spend_usd = spend_usd + excluded.spend_usd
                """,
                (
                    tenant_id,
                    month,
                    1 if cache_hit else 0,
                    prompt_tokens,
                    completion_tokens,
                    cost_usd,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM monthly_quotas WHERE tenant_id = ? AND month = ?",
                (tenant_id, month),
            ).fetchone()
            return QuotaTotals(
                tenant_id=tenant_id,
                month=month,
                request_count=int(row["request_count"]),
                cache_hits=int(row["cache_hits"]),
                prompt_tokens=int(row["prompt_tokens"]),
                completion_tokens=int(row["completion_tokens"]),
                spend_usd=round(float(row["spend_usd"]), 8),
            )

    async def ping(self) -> bool:
        async with self._lock:
            row = self._conn.execute("SELECT 1").fetchone()
            return row is not None


class InMemoryTTLCacheStore(CacheStore):
    """Async in-memory TTL cache for local runs and unit tests."""

    def __init__(self) -> None:
        self._items: dict[str, CachedResponse] = {}
        self._lock = asyncio.Lock()

    async def get(self, cache_key: str) -> CachedResponse | None:
        now = time.time()
        async with self._lock:
            entry = self._items.get(cache_key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._items.pop(cache_key, None)
                return None
            return entry

    async def set(self, cache_key: str, entry: CachedResponse, ttl_seconds: int) -> None:
        now = time.time()
        stamped = entry.model_copy(update={"created_at": now, "expires_at": now + ttl_seconds})
        async with self._lock:
            self._items[cache_key] = stamped

    async def ping(self) -> bool:
        return True


class RedisCacheStore(CacheStore):
    """Redis-backed CacheStore for local docker-compose deployments."""

    def __init__(self, redis_url: str) -> None:
        import redis.asyncio as aioredis

        self._client: Any = aioredis.from_url(redis_url, decode_responses=True)

    async def get(self, cache_key: str) -> CachedResponse | None:
        raw = await self._client.get(cache_key)
        if not raw:
            return None
        entry = CachedResponse.model_validate_json(raw)
        if entry.expires_at <= time.time():
            return None
        return entry

    async def set(self, cache_key: str, entry: CachedResponse, ttl_seconds: int) -> None:
        now = time.time()
        stamped = entry.model_copy(update={"created_at": now, "expires_at": now + ttl_seconds})
        await self._client.setex(cache_key, ttl_seconds, stamped.model_dump_json())

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except Exception:
            return False


class LocalJSONLAuditSink(AuditSink):
    """Date-partitioned immutable JSONL audit sink mirroring S3 Hive partitioning."""

    def __init__(self, base_dir: str) -> None:
        self._base = Path(base_dir)
        self._base.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self.events: list[AuditEvent] = []

    async def write_event(self, event: AuditEvent) -> str:
        now = datetime.now(UTC)
        partition = self._base / f"year={now:%Y}" / f"month={now:%m}" / f"day={now:%d}"
        partition.mkdir(parents=True, exist_ok=True)
        target = partition / "audit.jsonl"
        line = json.dumps(event.model_dump(mode="json"), separators=(",", ":")) + "\n"
        async with self._lock:
            self.events.append(event)
            await asyncio.to_thread(self._append_line, target, line)
        return str(target)

    @staticmethod
    def _append_line(path: Path, line: str) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    async def ping(self) -> bool:
        return self._base.exists()
