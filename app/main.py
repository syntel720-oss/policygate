"""FastAPI application entrypoint, lifespan wiring, health/readiness probes, and metrics."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import Settings, get_settings
from app.gateway.failover import FailoverOrchestrator, ModelRouting
from app.gateway.providers import (
    AnthropicProvider,
    BedrockProvider,
    LLMProvider,
    MockProvider,
    OpenAIProvider,
)
from app.gateway.router import router as v1_router
from app.middleware.logging import StructuredLoggingMiddleware, configure_logging
from app.middleware.rate_limit import TokenBucketLimiter
from app.storage.aws_stores import (
    DynamoDBQuotaStore,
    DynamoDBTenantStore,
    DynamoDBTTLCacheStore,
    S3AuditSink,
)
from app.storage.interfaces import CacheStore, StorageBundle
from app.storage.local_stores import (
    InMemoryTTLCacheStore,
    LocalJSONLAuditSink,
    RedisCacheStore,
    SQLiteQuotaStore,
    SQLiteTenantStore,
)


def build_storage(settings: Settings) -> StorageBundle:
    """Instantiate local (SQLite/Redis/JSONL) or AWS (DynamoDB/S3) storage backends."""
    if settings.storage_backend == "aws":
        return StorageBundle(
            tenants=DynamoDBTenantStore(settings.ddb_tenants_table, settings.aws_region),
            quotas=DynamoDBQuotaStore(settings.ddb_quotas_table, settings.aws_region),
            cache=DynamoDBTTLCacheStore(settings.ddb_cache_table, settings.aws_region),
            audit=S3AuditSink(settings.s3_audit_bucket, settings.aws_region),
        )

    cache: CacheStore = (
        RedisCacheStore(settings.redis_url)
        if settings.redis_url.strip()
        else InMemoryTTLCacheStore()
    )
    return StorageBundle(
        tenants=SQLiteTenantStore(settings.local_sqlite_path),
        quotas=SQLiteQuotaStore(settings.local_sqlite_path),
        cache=cache,
        audit=LocalJSONLAuditSink(settings.local_audit_dir),
    )


def _build_provider(name: str, settings: Settings, *, is_primary: bool) -> LLMProvider:
    if settings.provider_mode == "mock" or name == "mock":
        return MockProvider(
            name="mock_primary" if is_primary else "mock_secondary",
            latency_ms=(
                settings.mock_primary_latency_ms
                if is_primary
                else settings.mock_secondary_latency_ms
            ),
        )
    if name == "anthropic":
        return AnthropicProvider(
            api_key=settings.anthropic_api_key,
            timeout_seconds=settings.provider_timeout_seconds,
        )
    if name == "bedrock":
        return BedrockProvider(region=settings.bedrock_region)
    if name == "openai":
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            timeout_seconds=settings.provider_timeout_seconds,
        )
    raise ValueError(f"Unsupported provider: {name}")


def build_orchestrator(settings: Settings) -> FailoverOrchestrator:
    """Build primary -> secondary provider orchestrator from environment config."""
    primary = _build_provider(settings.primary_provider, settings, is_primary=True)
    secondary = _build_provider(settings.secondary_provider, settings, is_primary=False)

    if settings.provider_mode == "mock":
        routing = ModelRouting(
            primary_fast="mock-claude-haiku",
            primary_balanced="mock-claude-sonnet",
            secondary_fast="mock-gpt-4o-mini",
            secondary_balanced="mock-gpt-4o",
        )
    else:
        routing = ModelRouting(
            primary_fast=settings.primary_fast_model,
            primary_balanced=settings.primary_balanced_model,
            secondary_fast=settings.secondary_fast_model,
            secondary_balanced=settings.secondary_balanced_model,
        )

    return FailoverOrchestrator(
        primary=primary,
        secondary=secondary,
        routing=routing,
        max_retries=settings.primary_max_retries,
        base_delay_ms=settings.retry_base_delay_ms,
        allow_chaos_headers=settings.allow_chaos_headers,
    )


def create_app(
    *,
    settings: Settings | None = None,
    storage: StorageBundle | None = None,
    orchestrator: FailoverOrchestrator | None = None,
) -> FastAPI:
    """Create and configure a PolicyGate FastAPI application instance."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.settings = cfg
        application.state.storage = storage or build_storage(cfg)
        application.state.orchestrator = orchestrator or build_orchestrator(cfg)
        application.state.rate_limiter = TokenBucketLimiter()
        application.state.metrics = {
            "requests_total": 0.0,
            "cache_hits_total": 0.0,
            "failovers_total": 0.0,
            "pii_redacted_total": 0.0,
            "rate_limited_total": 0.0,
            "budget_blocked_total": 0.0,
            "provider_errors_total": 0.0,
            "spend_usd_total": 0.0,
        }
        yield

    app = FastAPI(
        title="PolicyGate — Enterprise AI Governance & FinOps Gateway",
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    app.add_middleware(StructuredLoggingMiddleware)
    app.include_router(v1_router)

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, str]:
        """Lightweight liveness probe for AWS ALB Target Group."""
        return {"status": "ok", "service": "policygate", "env": cfg.app_env}

    @app.get("/ready", tags=["ops"])
    async def ready() -> JSONResponse:
        """Readiness probe verifying storage backend connectivity."""
        checks = await app.state.storage.check_ready()
        all_ok = all(checks.values())
        return JSONResponse(
            status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"ready": all_ok, "checks": checks},
        )

    @app.get("/metrics", tags=["ops"], response_class=PlainTextResponse)
    async def metrics() -> str:
        """Prometheus exposition format metrics for dashboards and CloudWatch scraping."""
        m: dict[str, Any] = app.state.metrics
        lines = [
            "# HELP policygate_requests_total Total chat completion requests handled",
            "# TYPE policygate_requests_total counter",
            f"policygate_requests_total {int(m['requests_total'])}",
            f"policygate_cache_hits_total {int(m['cache_hits_total'])}",
            f"policygate_failovers_total {int(m['failovers_total'])}",
            f"policygate_pii_redacted_total {int(m['pii_redacted_total'])}",
            f"policygate_rate_limited_total {int(m['rate_limited_total'])}",
            f"policygate_budget_blocked_total {int(m['budget_blocked_total'])}",
            f"policygate_provider_errors_total {int(m['provider_errors_total'])}",
            f"policygate_spend_usd_total {m['spend_usd_total']:.8f}",
        ]
        return "\n".join(lines) + "\n"

    return app


app = create_app()
