"""Tests for Argon2id API key hashing, tenant-scoped JWTs, and 404 cross-tenant isolation."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.auth.models import Role
from app.auth.security import create_access_token, hash_secret, verify_secret
from app.config import Settings


@pytest.mark.asyncio
async def test_argon2_hash_never_stores_plaintext_key(
    app_instance: Any,
    tenant_alpha: dict[str, Any],
) -> None:
    record = await app_instance.state.storage.tenants.get_tenant("alpha")
    assert record is not None
    assert record.api_key_hash.startswith("$argon2id$")
    assert record.api_key_hash != tenant_alpha["api_key"]
    assert verify_secret(record.api_key_hash, tenant_alpha["api_key"]) is True
    assert verify_secret(record.api_key_hash, "pg_alpha.wrong-secret-key") is False
    assert verify_secret("corrupted-hash", tenant_alpha["api_key"]) is False


@pytest.mark.asyncio
async def test_duplicate_tenant_returns_409(
    client: httpx.AsyncClient,
    test_settings: Settings,
    tenant_alpha: dict[str, Any],
) -> None:
    resp = await client.post(
        "/v1/tenants",
        headers={"X-Admin-Key": test_settings.platform_admin_key},
        json={"tenant_id": "alpha", "name": "Duplicate Alpha"},
    )
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_tenant_creation_requires_platform_admin(
    client: httpx.AsyncClient,
    tenant_alpha: dict[str, Any],
) -> None:
    no_auth = await client.post("/v1/tenants", json={"tenant_id": "gamma", "name": "Gamma"})
    assert no_auth.status_code == 401

    tenant_jwt = await client.post(
        "/v1/tenants",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
        json={"tenant_id": "gamma", "name": "Gamma"},
    )
    assert tenant_jwt.status_code == 403


@pytest.mark.asyncio
async def test_cross_tenant_usage_returns_404_never_403(
    client: httpx.AsyncClient,
    tenant_alpha: dict[str, Any],
    tenant_beta: dict[str, Any],
) -> None:
    # Alpha can inspect its own usage
    own_resp = await client.get(
        "/v1/usage/alpha",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
    )
    assert own_resp.status_code == 200
    assert own_resp.json()["tenant_id"] == "alpha"

    # Alpha requesting Beta MUST get 404 (not 403) to prevent tenant enumeration
    cross_jwt = await client.get(
        "/v1/usage/beta",
        headers={"Authorization": f"Bearer {tenant_alpha['jwt']}"},
    )
    assert cross_jwt.status_code == 404

    # Same enforcement when authenticating via X-API-Key
    cross_key = await client.get(
        "/v1/usage/beta",
        headers={"X-API-Key": tenant_alpha["api_key"]},
    )
    assert cross_key.status_code == 404

    # Non-existent tenant ID also returns identical 404
    ghost = await client.get(
        "/v1/usage/nonexistent",
        headers={"Authorization": f"Bearer {tenant_beta['jwt']}"},
    )
    assert ghost.status_code == 404


@pytest.mark.asyncio
async def test_expired_and_invalid_tokens_rejected(
    client: httpx.AsyncClient,
    test_settings: Settings,
    tenant_alpha: dict[str, Any],
) -> None:
    expired_token, _ = create_access_token(
        tenant_id="alpha",
        role=Role.TENANT_USER,
        subject="tenant:alpha",
        settings=test_settings,
        expires_minutes=-5,
    )
    resp_exp = await client.get(
        "/v1/usage/alpha",
        headers={"Authorization": f"Bearer {expired_token}"},
    )
    assert resp_exp.status_code == 401

    resp_bad = await client.get(
        "/v1/usage/alpha",
        headers={"Authorization": "Bearer not.a.real.jwt"},
    )
    assert resp_bad.status_code == 401

    resp_bad_key = await client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": "invalid-format-key"},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp_bad_key.status_code == 401

    # Role escalation to platform_admin via /v1/auth/token must be rejected
    esc = await client.post(
        "/v1/auth/token",
        json={
            "tenant_id": "alpha",
            "api_key": tenant_alpha["api_key"],
            "role": "platform_admin",
        },
    )
    assert esc.status_code == 403


@pytest.mark.asyncio
async def test_health_ready_and_metrics_endpoints(client: httpx.AsyncClient) -> None:
    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert "X-Correlation-ID" in health.headers

    ready = await client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["ready"] is True

    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert "policygate_requests_total" in metrics.text

    # Sanity check hash helper works for arbitrary passwords too
    h = hash_secret("sample-password-123")
    assert verify_secret(h, "sample-password-123")
