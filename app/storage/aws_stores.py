"""AWS production storage implementations (DynamoDB + S3 via Gateway VPC Endpoints)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import boto3
from botocore.exceptions import ClientError

from app.auth.models import AuditEvent, CachedResponse, Role, TenantRecord
from app.storage.interfaces import AuditSink, CacheStore, QuotaStore, QuotaTotals, TenantStore


class DynamoDBTenantStore(TenantStore):
    """DynamoDB-backed TenantStore using conditional PutItem for uniqueness."""

    def __init__(self, table_name: str, region: str, resource: Any | None = None) -> None:
        ddb = resource or boto3.resource("dynamodb", region_name=region)
        self._table = ddb.Table(table_name)

    async def create_tenant(self, tenant: TenantRecord) -> None:
        item = {
            "tenant_id": tenant.tenant_id,
            "name": tenant.name,
            "api_key_hash": tenant.api_key_hash,
            "api_key_prefix": tenant.api_key_prefix,
            "role": tenant.role.value,
            "rpm_limit": int(tenant.rpm_limit),
            "monthly_budget_usd": Decimal(str(tenant.monthly_budget_usd)),
            "active": tenant.active,
            "created_at": tenant.created_at.isoformat(),
        }
        try:
            await asyncio.to_thread(
                self._table.put_item,
                Item=item,
                ConditionExpression="attribute_not_exists(tenant_id)",
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code == "ConditionalCheckFailedException":
                raise ValueError(f"Tenant '{tenant.tenant_id}' already exists") from exc
            raise

    async def get_tenant(self, tenant_id: str) -> TenantRecord | None:
        resp = await asyncio.to_thread(self._table.get_item, Key={"tenant_id": tenant_id})
        item = resp.get("Item")
        if not item:
            return None
        return TenantRecord(
            tenant_id=str(item["tenant_id"]),
            name=str(item["name"]),
            api_key_hash=str(item["api_key_hash"]),
            api_key_prefix=str(item["api_key_prefix"]),
            role=Role(str(item["role"])),
            rpm_limit=int(item["rpm_limit"]),
            monthly_budget_usd=float(item["monthly_budget_usd"]),
            active=bool(item.get("active", True)),
            created_at=datetime.fromisoformat(str(item["created_at"])),
        )

    async def ping(self) -> bool:
        try:
            await asyncio.to_thread(self._table.load)
            return True
        except Exception:
            return False


class DynamoDBQuotaStore(QuotaStore):
    """Atomic monthly quota tracking via DynamoDB UpdateItem ADD expressions."""

    def __init__(self, table_name: str, region: str, resource: Any | None = None) -> None:
        ddb = resource or boto3.resource("dynamodb", region_name=region)
        self._table = ddb.Table(table_name)

    async def get_monthly_totals(self, tenant_id: str, month: str) -> QuotaTotals:
        resp = await asyncio.to_thread(
            self._table.get_item,
            Key={"tenant_id": tenant_id, "month": month},
        )
        item = resp.get("Item")
        if not item:
            return QuotaTotals(tenant_id=tenant_id, month=month)
        return QuotaTotals(
            tenant_id=tenant_id,
            month=month,
            request_count=int(item.get("request_count", 0)),
            cache_hits=int(item.get("cache_hits", 0)),
            prompt_tokens=int(item.get("prompt_tokens", 0)),
            completion_tokens=int(item.get("completion_tokens", 0)),
            spend_usd=round(float(item.get("spend_usd", 0.0)), 8),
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
        resp = await asyncio.to_thread(
            self._table.update_item,
            Key={"tenant_id": tenant_id, "month": month},
            UpdateExpression=(
                "ADD request_count :one, cache_hits :hit, "
                "prompt_tokens :pt, completion_tokens :ct, spend_usd :cost"
            ),
            ExpressionAttributeValues={
                ":one": Decimal(1),
                ":hit": Decimal(1 if cache_hit else 0),
                ":pt": Decimal(prompt_tokens),
                ":ct": Decimal(completion_tokens),
                ":cost": Decimal(f"{cost_usd:.8f}"),
            },
            ReturnValues="ALL_NEW",
        )
        attrs = resp.get("Attributes", {})
        return QuotaTotals(
            tenant_id=tenant_id,
            month=month,
            request_count=int(attrs.get("request_count", 0)),
            cache_hits=int(attrs.get("cache_hits", 0)),
            prompt_tokens=int(attrs.get("prompt_tokens", 0)),
            completion_tokens=int(attrs.get("completion_tokens", 0)),
            spend_usd=round(float(attrs.get("spend_usd", 0.0)), 8),
        )

    async def ping(self) -> bool:
        try:
            await asyncio.to_thread(self._table.load)
            return True
        except Exception:
            return False


class DynamoDBTTLCacheStore(CacheStore):
    """Serverless tenant-isolated prompt cache using DynamoDB native TTL."""

    def __init__(self, table_name: str, region: str, resource: Any | None = None) -> None:
        ddb = resource or boto3.resource("dynamodb", region_name=region)
        self._table = ddb.Table(table_name)

    async def get(self, cache_key: str) -> CachedResponse | None:
        resp = await asyncio.to_thread(self._table.get_item, Key={"cache_key": cache_key})
        item = resp.get("Item")
        if not item:
            return None
        expires_at = float(item.get("expires_at", 0))
        if expires_at <= time.time():
            return None
        return CachedResponse(
            content=str(item["content"]),
            provider=str(item["provider"]),
            model=str(item["model"]),
            prompt_tokens=int(item["prompt_tokens"]),
            completion_tokens=int(item["completion_tokens"]),
            created_at=float(item["created_at"]),
            expires_at=expires_at,
        )

    async def set(self, cache_key: str, entry: CachedResponse, ttl_seconds: int) -> None:
        now = int(time.time())
        expires_at = now + ttl_seconds
        await asyncio.to_thread(
            self._table.put_item,
            Item={
                "cache_key": cache_key,
                "content": entry.content,
                "provider": entry.provider,
                "model": entry.model,
                "prompt_tokens": int(entry.prompt_tokens),
                "completion_tokens": int(entry.completion_tokens),
                "created_at": Decimal(now),
                "expires_at": Decimal(expires_at),
            },
        )

    async def ping(self) -> bool:
        try:
            await asyncio.to_thread(self._table.load)
            return True
        except Exception:
            return False


class S3AuditSink(AuditSink):
    """Immutable Hive-partitioned JSON audit log writer to S3 (SSE-KMS protected)."""

    def __init__(self, bucket_name: str, region: str, client: Any | None = None) -> None:
        self._bucket = bucket_name
        self._s3 = client or boto3.client("s3", region_name=region)

    async def write_event(self, event: AuditEvent) -> str:
        now = datetime.now(UTC)
        key = f"audit/year={now:%Y}/month={now:%m}/day={now:%d}/{uuid.uuid4()}.json"
        body = json.dumps(event.model_dump(mode="json"), separators=(",", ":")).encode("utf-8")
        await asyncio.to_thread(
            self._s3.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
        )
        return f"s3://{self._bucket}/{key}"

    async def ping(self) -> bool:
        try:
            await asyncio.to_thread(self._s3.head_bucket, Bucket=self._bucket)
            return True
        except Exception:
            return False
