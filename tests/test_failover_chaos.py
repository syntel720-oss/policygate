"""Chaos engineering tests verifying zero-dropped-request cross-provider failover."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from app.gateway.failover import FailoverOrchestrator, ModelRouting
from app.gateway.providers import LLMProvider, ProviderError, ProviderResponse


@pytest.mark.asyncio
async def test_chaos_header_429_and_503_trigger_automatic_secondary_failover(
    client: httpx.AsyncClient,
    tenant_alpha: dict[str, Any],
) -> None:
    for failure_code in ("429", "503"):
        resp = await client.post(
            "/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {tenant_alpha['jwt']}",
                "X-Simulate-Primary-Failure": failure_code,
                "X-PolicyGate-Cache-Control": "no-cache",
            },
            json={
                "model_tier": "fast",
                "messages": [{"role": "user", "content": f"Chaos check for {failure_code}"}],
            },
        )
        assert resp.status_code == 200
        assert resp.headers["X-PolicyGate-Failover"] == "true"
        assert resp.headers["X-PolicyGate-Provider"] == "mock_secondary"
        assert float(resp.headers["X-PolicyGate-Failover-Ms"]) > 0.0

        data = resp.json()
        assert data["failover_triggered"] is True
        assert data["provider"] == "mock_secondary"
        assert data["model"] == "mock-gpt-4o-mini"


@pytest.mark.asyncio
async def test_concurrent_chaos_burst_achieves_zero_dropped_requests(
    client: httpx.AsyncClient,
    test_settings: Any,
) -> None:
    create = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={
            "tenant_id": "chaos-load",
            "name": "Chaos Verification Tenant",
            "rpm_limit": 500,
            "monthly_budget_usd": 100.0,
        },
    )
    assert create.status_code == 201
    api_key = create.json()["api_key"]

    async def _call(idx: int) -> httpx.Response:
        return await client.post(
            "/v1/chat/completions",
            headers={
                "X-API-Key": api_key,
                "X-Simulate-Primary-Failure": "429",
                "X-PolicyGate-Cache-Control": "no-cache",
            },
            json={"messages": [{"role": "user", "content": f"Burst resilience check {idx}"}]},
        )

    responses = await asyncio.gather(*[_call(i) for i in range(25)])
    assert all(r.status_code == 200 for r in responses)
    assert all(r.headers["X-PolicyGate-Failover"] == "true" for r in responses)
    assert all(r.json()["provider"] == "mock_secondary" for r in responses)


@pytest.mark.asyncio
async def test_both_providers_failing_returns_502() -> None:
    class _FailingProvider(LLMProvider):
        def __init__(self, name: str) -> None:
            self.name = name

        async def complete(self, **kwargs: Any) -> ProviderResponse:
            raise ProviderError("down", provider=self.name, status_code=503, retryable=True)

    orch = FailoverOrchestrator(
        primary=_FailingProvider("primary_down"),
        secondary=_FailingProvider("secondary_down"),
        routing=ModelRouting("p-fast", "p-bal", "s-fast", "s-bal"),
        max_retries=1,
        base_delay_ms=1,
    )
    with pytest.raises(ProviderError) as exc_info:
        await orch.execute(
            model_tier="fast",
            messages=[],
            temperature=0.0,
            max_tokens=32,
        )
    assert exc_info.value.provider == "secondary_down"
