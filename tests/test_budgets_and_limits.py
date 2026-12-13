"""Tests for per-tenant token-bucket rate limiting (429 + Retry-After) and monthly budget caps."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.config import Settings


@pytest.mark.asyncio
async def test_token_bucket_enforces_429_with_retry_after_and_tenant_isolation(
    client: httpx.AsyncClient,
    test_settings: Settings,
    tenant_beta: dict[str, Any],
) -> None:
    # Create a tightly rate-limited tenant (2 RPM)
    create = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={
            "tenant_id": "tight-rpm",
            "name": "Tight RPM Team",
            "rpm_limit": 2,
            "monthly_budget_usd": 50.0,
        },
    )
    assert create.status_code == 201
    api_key = create.json()["api_key"]

    # First 2 requests succeed
    for i in range(2):
        ok = await client.post(
            "/v1/chat/completions",
            headers={"X-API-Key": api_key},
            json={"messages": [{"role": "user", "content": f"unique prompt {i}"}]},
        )
        assert ok.status_code == 200
        assert ok.headers["X-RateLimit-Limit"] == "2"

    # 3rd immediate request hits 429 + Retry-After
    limited = await client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": api_key},
        json={"messages": [{"role": "user", "content": "third prompt blocked"}]},
    )
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.headers["X-RateLimit-Remaining"] == "0"

    # Separate tenant 'beta' is completely unaffected by 'tight-rpm' exhaustion
    beta_ok = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tenant_beta['jwt']}"},
        json={"messages": [{"role": "user", "content": "beta runs smoothly"}]},
    )
    assert beta_ok.status_code == 200


@pytest.mark.asyncio
async def test_monthly_budget_cap_fails_closed_before_llm_invocation(
    client: httpx.AsyncClient,
    test_settings: Settings,
) -> None:
    # Create a tenant with an ultra-tiny budget ($0.0001) so 1 completion exceeds it
    create = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={
            "tenant_id": "tiny-budget",
            "name": "Tiny FinOps Cap",
            "rpm_limit": 100,
            "monthly_budget_usd": 0.0001,
        },
    )
    assert create.status_code == 201
    api_key = create.json()["api_key"]

    first = await client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": api_key},
        json={
            "model_tier": "balanced",
            "messages": [{"role": "user", "content": "Run a balanced model inference request."}],
        },
    )
    assert first.status_code == 200
    assert first.json()["usage"]["cost_usd"] > 0.0001

    # Second call must fail closed with 402 Payment Required before invoking upstream LLM
    blocked = await client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": api_key},
        json={
            "model_tier": "balanced",
            "messages": [{"role": "user", "content": "This request must be blocked by budget."}],
        },
    )
    assert blocked.status_code == 402
    assert "budget" in blocked.json()["detail"].lower()

    # Usage endpoint accurately reflects 100%+ utilization and $0 remaining
    usage = await client.get("/v1/usage/tiny-budget", headers={"X-API-Key": api_key})
    assert usage.status_code == 200
    data = usage.json()
    assert data["remaining_budget_usd"] == 0.0
    assert data["budget_utilization_pct"] >= 100.0
