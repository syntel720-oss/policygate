"""Shared isolated test fixtures for PolicyGate."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from app.config import Settings
from app.main import build_orchestrator, build_storage, create_app


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Isolated deterministic settings backed by temp SQLite + temp audit dir."""
    return Settings(
        app_env="test",
        log_level="WARNING",
        jwt_secret_key="test-jwt-secret-key-with-plenty-of-entropy-0123456789",
        platform_admin_key="test-platform-admin-key-secret",
        storage_backend="local",
        local_sqlite_path=str(tmp_path / "policygate_test.db"),
        local_audit_dir=str(tmp_path / "audit"),
        redis_url="",
        provider_mode="mock",
        primary_provider="mock",
        secondary_provider="mock",
        allow_chaos_headers=True,
        primary_max_retries=2,
        retry_base_delay_ms=5,
        mock_primary_latency_ms=1,
        mock_secondary_latency_ms=2,
        cache_ttl_seconds=60,
        budget_exceeded_status=402,
    )


@pytest_asyncio.fixture
async def app_instance(test_settings: Settings) -> AsyncIterator[Any]:
    """Fresh FastAPI app instance with isolated stores and orchestrator."""
    storage = build_storage(test_settings)
    orchestrator = build_orchestrator(test_settings)
    application = create_app(
        settings=test_settings,
        storage=storage,
        orchestrator=orchestrator,
    )
    async with application.router.lifespan_context(application):
        yield application


@pytest_asyncio.fixture
async def client(app_instance: Any) -> AsyncIterator[httpx.AsyncClient]:
    """Async HTTPX client mounted directly against the ASGI app."""
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest_asyncio.fixture
async def tenant_alpha(client: httpx.AsyncClient, test_settings: Settings) -> dict[str, Any]:
    """Provision tenant 'alpha' with API key and tenant-scoped JWT."""
    create_resp = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={
            "tenant_id": "alpha",
            "name": "Alpha Engineering",
            "rpm_limit": 30,
            "monthly_budget_usd": 50.0,
        },
    )
    assert create_resp.status_code == 201
    tenant_data = create_resp.json()

    tok_resp = await client.post(
        "/v1/auth/token",
        json={"tenant_id": "alpha", "api_key": tenant_data["api_key"]},
    )
    assert tok_resp.status_code == 200
    tenant_data["jwt"] = tok_resp.json()["access_token"]
    return tenant_data


@pytest_asyncio.fixture
async def tenant_beta(client: httpx.AsyncClient, test_settings: Settings) -> dict[str, Any]:
    """Provision a second isolated tenant 'beta'."""
    create_resp = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={
            "tenant_id": "beta",
            "name": "Beta Data Science",
            "rpm_limit": 30,
            "monthly_budget_usd": 50.0,
        },
    )
    assert create_resp.status_code == 201
    tenant_data = create_resp.json()

    tok_resp = await client.post(
        "/v1/auth/token",
        json={"tenant_id": "beta", "api_key": tenant_data["api_key"]},
    )
    assert tok_resp.status_code == 200
    tenant_data["jwt"] = tok_resp.json()["access_token"]
    return tenant_data
