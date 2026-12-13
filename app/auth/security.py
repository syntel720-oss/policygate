"""Argon2id API key hashing, tenant-scoped JWT issuance/verification, and RBAC dependencies."""

from __future__ import annotations

import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Header, HTTPException, Request, status

from app.auth.models import Principal, Role, TenantRecord
from app.config import Settings

# Tuned Argon2id parameters balancing security and gateway auth responsiveness.
_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2, hash_len=32, salt_len=16)
_JWT_ISSUER = "policygate"


def generate_tenant_api_key(tenant_id: str) -> tuple[str, str]:
    """Generate a high-entropy tenant API key and its non-secret display prefix.

    Format: ``pg_<tenant_id>.<random_urlsafe>`` so the gateway can extract tenant_id
    and perform a constant-time Argon2id verification against the stored hash.
    """
    token = secrets.token_urlsafe(32)
    raw_key = f"pg_{tenant_id}.{token}"
    prefix = f"pg_{tenant_id}.{token[:6]}..."
    return raw_key, prefix


def extract_tenant_from_api_key(raw_key: str) -> str | None:
    """Parse tenant_id from a formatted ``pg_<tenant_id>.<secret>`` API key."""
    if not raw_key.startswith("pg_") or "." not in raw_key:
        return None
    head, secret_part = raw_key.split(".", 1)
    if not secret_part or len(head) <= 3:
        return None
    return head[3:]


def hash_secret(raw_secret: str) -> str:
    """Hash an API key or password using Argon2id."""
    return str(_HASHER.hash(raw_secret))


def verify_secret(stored_hash: str, raw_secret: str) -> bool:
    """Verify a raw secret against an Argon2id hash."""
    try:
        return bool(_HASHER.verify(stored_hash, raw_secret))
    except (VerifyMismatchError, InvalidHashError):
        return False


def create_access_token(
    *,
    tenant_id: str,
    role: Role,
    subject: str,
    settings: Settings,
    expires_minutes: int | None = None,
) -> tuple[str, int]:
    """Issue a signed, tenant-scoped JWT."""
    ttl_min = expires_minutes if expires_minutes is not None else settings.jwt_expiry_minutes
    now = datetime.now(UTC)
    exp = now + timedelta(minutes=ttl_min)
    payload: dict[str, Any] = {
        "iss": _JWT_ISSUER,
        "sub": subject,
        "tenant_id": tenant_id,
        "role": role.value,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
        "jti": str(uuid.uuid4()),
    }
    encoded = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return str(encoded), ttl_min * 60


def decode_access_token(token: str, settings: Settings) -> Principal:
    """Verify JWT signature, expiry, issuer, and extract tenant-scoped Principal."""
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            issuer=_JWT_ISSUER,
            options={"require": ["exp", "iat", "sub", "tenant_id", "role"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Access token expired",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid access token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    try:
        role = Role(str(payload["role"]))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token role claim",
        ) from exc

    return Principal(
        tenant_id=str(payload["tenant_id"]),
        role=role,
        auth_method="jwt",
        subject=str(payload["sub"]),
    )


async def require_platform_admin(
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Principal:
    """Authenticate a platform administrator via X-Admin-Key or platform_admin JWT."""
    settings: Settings = request.app.state.settings
    if x_admin_key and hmac.compare_digest(x_admin_key, settings.platform_admin_key):
        return Principal(
            tenant_id="_platform",
            role=Role.PLATFORM_ADMIN,
            auth_method="api_key",
            subject="platform_admin_key",
        )
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        principal = decode_access_token(token, settings)
        if principal.role == Role.PLATFORM_ADMIN:
            return principal
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform admin privileges required",
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Platform administrator authentication required",
    )


async def authenticate_tenant_request(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> tuple[Principal, TenantRecord]:
    """Authenticate either a tenant-scoped JWT or a tenant API key and load TenantRecord."""
    settings: Settings = request.app.state.settings
    tenant_store = request.app.state.storage.tenants

    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        principal = decode_access_token(token, settings)
        if principal.role == Role.PLATFORM_ADMIN:
            # Platform admin JWTs are valid on admin routes; tenant completion routes need a tenant.
            tenant = await tenant_store.get_tenant(principal.tenant_id)
            if tenant is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Tenant context not found",
                )
            return principal, tenant

        tenant = await tenant_store.get_tenant(principal.tenant_id)
        if tenant is None or not tenant.active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Tenant inactive or unknown",
            )
        return principal, tenant

    if x_api_key:
        tenant_id = extract_tenant_from_api_key(x_api_key)
        if not tenant_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key format",
            )
        tenant = await tenant_store.get_tenant(tenant_id)
        if tenant is None or not tenant.active or not verify_secret(tenant.api_key_hash, x_api_key):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key",
            )
        principal = Principal(
            tenant_id=tenant.tenant_id,
            role=tenant.role,
            auth_method="api_key",
            subject=f"tenant:{tenant.tenant_id}",
        )
        return principal, tenant

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing Authorization Bearer token or X-API-Key header",
        headers={"WWW-Authenticate": "Bearer"},
    )


def enforce_tenant_scope(principal: Principal, requested_tenant_id: str) -> None:
    """Enforce strict cross-tenant isolation by returning 404 (never 403) on mismatch."""
    if principal.role == Role.PLATFORM_ADMIN:
        return
    if principal.tenant_id != requested_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Resource not found",
        )


AuthenticatedTenant = Depends(authenticate_tenant_request)
PlatformAdminDep = Depends(require_platform_admin)
