"""Authentication, tenancy, gateway, and audit Pydantic schemas."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class Role(StrEnum):
    """Role-based access control levels."""

    TENANT_USER = "tenant_user"
    TENANT_ADMIN = "tenant_admin"
    PLATFORM_ADMIN = "platform_admin"


class TenantRecord(BaseModel):
    """Persisted tenant configuration and hashed credentials."""

    tenant_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    name: str = Field(min_length=1, max_length=120)
    api_key_hash: str
    api_key_prefix: str
    role: Role = Role.TENANT_ADMIN
    rpm_limit: int = Field(default=60, ge=1, le=100_000)
    monthly_budget_usd: float = Field(default=100.0, gt=0.0, le=10_000_000.0)
    active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TenantCreateRequest(BaseModel):
    """Admin payload to onboard a new enterprise tenant."""

    tenant_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    name: str = Field(min_length=1, max_length=120)
    rpm_limit: int = Field(default=60, ge=1, le=100_000)
    monthly_budget_usd: float = Field(default=100.0, gt=0.0, le=10_000_000.0)
    role: Role = Role.TENANT_ADMIN


class TenantCreateResponse(BaseModel):
    """Returned once on tenant creation; raw api_key is never retrievable again."""

    tenant_id: str
    name: str
    api_key: str
    api_key_prefix: str
    role: Role
    rpm_limit: int
    monthly_budget_usd: float
    created_at: datetime


class TokenRequest(BaseModel):
    """Exchange a tenant API key for a short-lived tenant-scoped JWT."""

    tenant_id: str = Field(min_length=2, max_length=64)
    api_key: str = Field(min_length=16, max_length=256)
    role: Role | None = None


class TokenResponse(BaseModel):
    """Issued tenant-scoped JWT bearer token."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int
    tenant_id: str
    role: Role


class Principal(BaseModel):
    """Authenticated caller identity extracted from JWT or API key."""

    tenant_id: str
    role: Role
    auth_method: Literal["jwt", "api_key"]
    subject: str


class ChatMessage(BaseModel):
    """Single conversation turn."""

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=100_000)


class ChatCompletionRequest(BaseModel):
    """OpenAI/Anthropic-compatible normalized chat completion request."""

    model_tier: Literal["fast", "balanced"] = "fast"
    messages: list[ChatMessage] = Field(min_length=1, max_length=64)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    max_tokens: int = Field(default=512, ge=1, le=8192)


class CompletionUsage(BaseModel):
    """Token and USD accounting for a single completion."""

    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)


class ChatCompletionResponse(BaseModel):
    """Normalized gateway response returned to client teams."""

    id: str
    tenant_id: str
    provider: str
    model: str
    model_tier: Literal["fast", "balanced"]
    content: str
    usage: CompletionUsage
    cache_hit: bool = False
    failover_triggered: bool = False
    failover_ms: float = 0.0
    pii_redacted: bool = False
    redaction_types: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0


class UsageSummary(BaseModel):
    """Current-month tenant FinOps utilization and remaining budget."""

    tenant_id: str
    month: str
    request_count: int
    cache_hits: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    spend_usd: float
    monthly_budget_usd: float
    remaining_budget_usd: float
    budget_utilization_pct: float


class CachedResponse(BaseModel):
    """Tenant-scoped cached completion entry."""

    content: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    created_at: float
    expires_at: float


class AuditEvent(BaseModel):
    """Immutable compliance and FinOps audit log record (zero raw PII)."""

    timestamp: str
    correlation_id: str
    tenant_id: str
    provider: str
    model: str
    model_tier: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    cache_hit: bool
    failover_triggered: bool
    failover_ms: float
    pii_redacted: bool
    redaction_types: list[str]
    total_latency_ms: float
    status_code: int = 200
