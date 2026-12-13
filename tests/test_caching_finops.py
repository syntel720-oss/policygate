"""Tests for tenant-isolated prompt caching, TTL expiration, FinOps savings, and adapters."""

from __future__ import annotations

import io
import json
import time
from typing import Any

import httpx
import pytest

from app.auth.models import AuditEvent, CachedResponse, ChatMessage, TenantRecord
from app.gateway.providers import AnthropicProvider, BedrockProvider, OpenAIProvider, ProviderError
from app.storage.aws_stores import (
    DynamoDBQuotaStore,
    DynamoDBTenantStore,
    DynamoDBTTLCacheStore,
    S3AuditSink,
)
from app.storage.local_stores import InMemoryTTLCacheStore


@pytest.mark.asyncio
async def test_cache_hit_saves_100_percent_and_isolates_tenants(
    client: httpx.AsyncClient,
    tenant_alpha: dict[str, Any],
    tenant_beta: dict[str, Any],
) -> None:
    prompt_payload = {
        "model_tier": "fast",
        "temperature": 0.0,
        "messages": [{"role": "user", "content": "Explain AWS Gateway VPC Endpoints in 2 lines."}],
    }

    # 1st call for alpha -> MISS with real token cost
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
        json=prompt_payload,
    )
    assert r1.status_code == 200
    assert r1.headers["X-PolicyGate-Cache"] == "MISS"
    assert r1.json()["cache_hit"] is False
    first_cost = r1.json()["usage"]["cost_usd"]
    assert first_cost > 0.0

    # 2nd call for alpha with extra whitespace (normalized!) -> HIT with $0.00 cost
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
        json={
            "model_tier": "fast",
            "temperature": 0.0,
            "messages": [
                {"role": "user", "content": "  Explain AWS Gateway   VPC Endpoints in 2 lines. "}
            ],
        },
    )
    assert r2.status_code == 200
    assert r2.headers["X-PolicyGate-Cache"] == "HIT"
    assert r2.json()["cache_hit"] is True
    assert r2.json()["usage"]["cost_usd"] == 0.0
    assert r2.json()["content"] == r1.json()["content"]

    # Same prompt sent by tenant 'beta' MUST be a MISS (never share cache across tenants!)
    r3 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant_beta['jwt']}"},
        json=prompt_payload,
    )
    assert r3.status_code == 200
    assert r3.headers["X-PolicyGate-Cache"] == "MISS"
    assert r3.json()["cache_hit"] is False

    # Confirm FinOps usage counters recorded 2 requests & 1 cache hit for alpha
    usage = await client.get(
        "/v1/usage/alpha",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
    )
    assert usage.status_code == 200
    assert usage.json()["request_count"] == 2
    assert usage.json()["cache_hits"] == 1
    assert usage.json()["spend_usd"] == pytest.approx(first_cost, rel=1e-6)


@pytest.mark.asyncio
async def test_cache_ttl_expiration_behaves_deterministically() -> None:
    cache = InMemoryTTLCacheStore()
    now = time.time()
    entry = CachedResponse(
        content="cached-answer",
        provider="mock_primary",
        model="mock-claude-haiku",
        prompt_tokens=10,
        completion_tokens=20,
        created_at=now,
        expires_at=now + 10,
    )
    await cache.set("alpha:key1", entry, ttl_seconds=10)
    assert await cache.get("alpha:key1") is not None

    # Force expiry in the past
    await cache.set("alpha:key2", entry, ttl_seconds=-1)
    assert await cache.get("alpha:key2") is None


@pytest.mark.asyncio
async def test_live_provider_adapters_with_mocked_transports() -> None:
    msgs = [
        ChatMessage(role="system", content="Be concise."),
        ChatMessage(role="user", content="Hello"),
    ]

    # Anthropic adapter success + retryable 429
    def _anth_handler(req: httpx.Request) -> httpx.Response:
        if req.headers.get("x-api-key") == "fail-429":
            return httpx.Response(429, json={"error": "rate_limited"})
        return httpx.Response(
            200,
            json={
                "model": "claude-haiku-4-5-20251001",
                "content": [{"type": "text", "text": "Hi from Claude"}],
                "usage": {"input_tokens": 12, "output_tokens": 8},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_anth_handler)) as anth_client:
        anth = AnthropicProvider(api_key="test-key", client=anth_client)
        ok = await anth.complete(
            model="claude-haiku-4-5-20251001",
            messages=msgs,
            temperature=0.0,
            max_tokens=64,
        )
        assert ok.content == "Hi from Claude"
        assert ok.prompt_tokens == 12

        anth_429 = AnthropicProvider(api_key="fail-429", client=anth_client)
        with pytest.raises(ProviderError) as exc:
            await anth_429.complete(
                model="claude-haiku-4-5-20251001",
                messages=msgs,
                temperature=0.0,
                max_tokens=64,
            )
        assert exc.value.retryable is True

    # OpenAI adapter success
    def _oai_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "Hi from OpenAI"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 6},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_oai_handler)) as oai_client:
        oai = OpenAIProvider(api_key="test-key", client=oai_client)
        res = await oai.complete(
            model="gpt-4o-mini",
            messages=msgs,
            temperature=0.0,
            max_tokens=64,
        )
        assert res.content == "Hi from OpenAI"

    # Bedrock adapter with fake boto3 client
    class _FakeBedrockClient:
        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            body = json.dumps(
                {
                    "content": [{"type": "text", "text": "Hi from Bedrock"}],
                    "usage": {"input_tokens": 15, "output_tokens": 9},
                }
            ).encode("utf-8")
            return {"body": io.BytesIO(body)}

    bedrock = BedrockProvider(region="us-east-1", client=_FakeBedrockClient())
    bres = await bedrock.complete(
        model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
        messages=msgs,
        temperature=0.0,
        max_tokens=64,
    )
    assert bres.content == "Hi from Bedrock"
    assert bres.completion_tokens == 9


@pytest.mark.asyncio
async def test_aws_store_adapters_with_in_memory_fakes() -> None:
    class _FakeTable:
        def __init__(self) -> None:
            self.items: dict[tuple[str, ...], dict[str, Any]] = {}

        def load(self) -> None:
            return None

        def put_item(self, Item: dict[str, Any], **_kwargs: Any) -> None:  # noqa: N803
            key = (str(Item.get("tenant_id", Item.get("cache_key"))),)
            self.items[key] = dict(Item)

        def get_item(self, Key: dict[str, Any]) -> dict[str, Any]:  # noqa: N803
            if "month" in Key:
                k: tuple[str, ...] = (str(Key["tenant_id"]), str(Key["month"]))
            else:
                k = (str(Key.get("tenant_id", Key.get("cache_key"))),)
            item = self.items.get(k)
            return {"Item": item} if item else {}

        def update_item(
            self,
            Key: dict[str, Any],  # noqa: N803
            ExpressionAttributeValues: dict[str, Any],  # noqa: N803
            **_kwargs: Any,
        ) -> dict[str, Any]:
            k = (str(Key["tenant_id"]), str(Key["month"]))
            cur = self.items.setdefault(
                k,
                {
                    "tenant_id": Key["tenant_id"],
                    "month": Key["month"],
                    "request_count": 0,
                    "cache_hits": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "spend_usd": 0,
                },
            )
            cur["request_count"] += ExpressionAttributeValues[":one"]
            cur["cache_hits"] += ExpressionAttributeValues[":hit"]
            cur["prompt_tokens"] += ExpressionAttributeValues[":pt"]
            cur["completion_tokens"] += ExpressionAttributeValues[":ct"]
            cur["spend_usd"] += ExpressionAttributeValues[":cost"]
            return {"Attributes": cur}

    class _FakeDDB:
        def __init__(self) -> None:
            self.tables: dict[str, _FakeTable] = {}

        def Table(self, name: str) -> _FakeTable:  # noqa: N802
            return self.tables.setdefault(name, _FakeTable())

    class _FakeS3:
        def __init__(self) -> None:
            self.objects: dict[str, bytes] = {}

        def head_bucket(self, **_kwargs: Any) -> None:
            return None

        def put_object(self, **kwargs: Any) -> None:
            self.objects[kwargs["Key"]] = kwargs["Body"]

    ddb = _FakeDDB()
    s3 = _FakeS3()

    t_store = DynamoDBTenantStore("tenants", "us-east-1", resource=ddb)
    rec = TenantRecord(
        tenant_id="aws-team",
        name="AWS Team",
        api_key_hash="$argon2id$stub",
        api_key_prefix="pg_aws-team.abc...",
    )
    await t_store.create_tenant(rec)
    loaded = await t_store.get_tenant("aws-team")
    assert loaded is not None and loaded.name == "AWS Team"
    assert await t_store.ping() is True

    q_store = DynamoDBQuotaStore("quotas", "us-east-1", resource=ddb)
    totals = await q_store.record_usage(
        tenant_id="aws-team",
        month="2026-12",
        prompt_tokens=100,
        completion_tokens=50,
        cost_usd=0.00035,
        cache_hit=False,
    )
    assert totals.request_count == 1
    assert totals.spend_usd == pytest.approx(0.00035, rel=1e-6)
    assert await q_store.ping() is True

    c_store = DynamoDBTTLCacheStore("cache", "us-east-1", resource=ddb)
    now = time.time()
    await c_store.set(
        "aws-team:hash",
        CachedResponse(
            content="cached-ddb",
            provider="bedrock",
            model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
            prompt_tokens=10,
            completion_tokens=10,
            created_at=now,
            expires_at=now + 60,
        ),
        ttl_seconds=60,
    )
    got = await c_store.get("aws-team:hash")
    assert got is not None and got.content == "cached-ddb"
    assert await c_store.ping() is True

    sink = S3AuditSink("audit-bucket", "us-east-1", client=s3)
    uri = await sink.write_event(
        AuditEvent(
            timestamp="2026-12-13T00:00:00Z",
            correlation_id="cid-1",
            tenant_id="aws-team",
            provider="bedrock",
            model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
            model_tier="fast",
            prompt_tokens=10,
            completion_tokens=10,
            cost_usd=0.00006,
            cache_hit=False,
            failover_triggered=False,
            failover_ms=0.0,
            pii_redacted=False,
            redaction_types=[],
            total_latency_ms=14.2,
        )
    )
    assert uri.startswith("s3://audit-bucket/audit/year=")
    assert len(s3.objects) == 1
    assert await sink.ping() is True
