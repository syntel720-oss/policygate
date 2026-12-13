"""Environment-driven configuration with fail-fast validation."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded exclusively from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Runtime
    app_env: str = Field(default="local")
    log_level: str = Field(default="INFO")
    port: int = Field(default=8000, ge=1, le=65535)

    # Security & JWT (zero hardcoded production secrets)
    jwt_secret_key: str = Field(
        default="local-dev-only-change-before-deploy-32chars-min",
        min_length=32,
    )
    jwt_algorithm: str = Field(default="HS256")
    jwt_expiry_minutes: int = Field(default=60, ge=1, le=1440)
    platform_admin_key: str = Field(
        default="local-platform-admin-bootstrap-key-change-me",
        min_length=16,
    )

    # Storage backends
    storage_backend: Literal["local", "aws"] = Field(default="local")
    local_sqlite_path: str = Field(default="./data/policygate.db")
    local_audit_dir: str = Field(default="./data/audit")
    redis_url: str = Field(default="")

    # AWS resources
    aws_region: str = Field(default="us-east-1")
    ddb_tenants_table: str = Field(default="policygate-dev-tenants")
    ddb_quotas_table: str = Field(default="policygate-dev-quotas")
    ddb_cache_table: str = Field(default="policygate-dev-cache")
    s3_audit_bucket: str = Field(default="policygate-dev-audit-logs")
    cache_ttl_seconds: int = Field(default=3600, ge=1, le=86400 * 30)

    # Provider routing & failover
    provider_mode: Literal["mock", "live"] = Field(default="mock")
    primary_provider: Literal["anthropic", "bedrock", "openai", "mock"] = Field(default="anthropic")
    secondary_provider: Literal["anthropic", "bedrock", "openai", "mock"] = Field(default="openai")
    anthropic_api_key: str = Field(default="")
    openai_api_key: str = Field(default="")
    bedrock_region: str = Field(default="us-east-1")

    primary_fast_model: str = Field(default="claude-haiku-4-5-20251001")
    primary_balanced_model: str = Field(default="claude-sonnet-4-6")
    secondary_fast_model: str = Field(default="gpt-4o-mini")
    secondary_balanced_model: str = Field(default="gpt-4o")

    # Guardrails & resilience
    budget_exceeded_status: Literal[402, 429] = Field(default=402)
    allow_chaos_headers: bool = Field(default=True)
    primary_max_retries: int = Field(default=2, ge=0, le=5)
    retry_base_delay_ms: int = Field(default=25, ge=1, le=2000)
    provider_timeout_seconds: float = Field(default=15.0, gt=0.1, le=120.0)

    # Deterministic mock latency controls
    mock_primary_latency_ms: int = Field(default=8, ge=0, le=5000)
    mock_secondary_latency_ms: int = Field(default=12, ge=0, le=5000)

    @field_validator("jwt_secret_key")
    @classmethod
    def validate_secret_strength(cls, value: str) -> str:
        if len(value.strip()) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters long")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached process settings."""
    return Settings()
