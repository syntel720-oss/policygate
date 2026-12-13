"""PolicyGate REST API router enforcing the 7-step enterprise governance & FinOps pipeline."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request, Response, status

from app.auth.models import (
    AuditEvent,
    CachedResponse,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    CompletionUsage,
    Principal,
    TenantCreateRequest,
    TenantCreateResponse,
    TenantRecord,
    TokenRequest,
    TokenResponse,
    UsageSummary,
)
from app.auth.security import (
    AuthenticatedTenant,
    PlatformAdminDep,
    create_access_token,
    enforce_tenant_scope,
    generate_tenant_api_key,
    hash_secret,
    verify_secret,
)
from app.config import Settings
from app.gateway.failover import FailoverOrchestrator
from app.gateway.pricing import calculate_cost_usd
from app.gateway.providers import ProviderError
from app.middleware.pii_redactor import redact_messages
from app.middleware.rate_limit import TokenBucketLimiter
from app.storage.interfaces import StorageBundle

router = APIRouter(prefix="/v1", tags=["policygate"])
_logger = logging.getLogger("policygate.router")


def _current_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _normalize_cache_key(
    *,
    tenant_id: str,
    model_tier: str,
    messages: list[ChatMessage],
    temperature: float,
) -> str:
    """Deterministic tenant-isolated SHA-256 cache key (never shared across tenants)."""
    normalized = [
        {"role": m.role, "content": " ".join(m.content.strip().split())}
        for m in messages
    ]
    payload = json.dumps(
        {
            "tenant_id": tenant_id,
            "model_tier": model_tier,
            "temperature": round(temperature, 4),
            "messages": normalized,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{tenant_id}:{digest}"


async def _write_audit_safe(storage: StorageBundle, event: AuditEvent) -> None:
    try:
        await storage.audit.write_event(event)
    except Exception:
        _logger.exception("audit_sink_write_failed")


@router.post(
    "/tenants",
    response_model=TenantCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_tenant(
    body: TenantCreateRequest,
    request: Request,
    _admin: Principal = PlatformAdminDep,
) -> TenantCreateResponse:
    """Onboard a new enterprise tenant and issue a one-time Argon2id-hashed API key."""
    storage: StorageBundle = request.app.state.storage
    raw_key, prefix = generate_tenant_api_key(body.tenant_id)
    record = TenantRecord(
        tenant_id=body.tenant_id,
        name=body.name,
        api_key_hash=hash_secret(raw_key),
        api_key_prefix=prefix,
        role=body.role,
        rpm_limit=body.rpm_limit,
        monthly_budget_usd=body.monthly_budget_usd,
    )
    try:
        await storage.tenants.create_tenant(record)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return TenantCreateResponse(
        tenant_id=record.tenant_id,
        name=record.name,
        api_key=raw_key,
        api_key_prefix=record.api_key_prefix,
        role=record.role,
        rpm_limit=record.rpm_limit,
        monthly_budget_usd=record.monthly_budget_usd,
        created_at=record.created_at,
    )


@router.post("/auth/token", response_model=TokenResponse)
async def issue_token(body: TokenRequest, request: Request) -> TokenResponse:
    """Exchange a valid tenant API key for a short-lived tenant-scoped JWT."""
    settings: Settings = request.app.state.settings
    storage: StorageBundle = request.app.state.storage

    tenant = await storage.tenants.get_tenant(body.tenant_id)
    if tenant is None or not tenant.active or not verify_secret(tenant.api_key_hash, body.api_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid tenant credentials",
        )

    requested_role = body.role or tenant.role
    # Never allow privilege escalation beyond the tenant's provisioned role.
    if requested_role != tenant.role and requested_role.value == "platform_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot escalate to platform_admin role",
        )

    token, expires_in = create_access_token(
        tenant_id=tenant.tenant_id,
        role=requested_role,
        subject=f"tenant:{tenant.tenant_id}",
        settings=settings,
    )
    return TokenResponse(
        access_token=token,
        expires_in=expires_in,
        tenant_id=tenant.tenant_id,
        role=requested_role,
    )


@router.get("/usage/{tenant_id}", response_model=UsageSummary)
async def get_tenant_usage(
    tenant_id: str,
    request: Request,
    auth: tuple[Principal, TenantRecord] = AuthenticatedTenant,
) -> UsageSummary:
    """Return current-month FinOps spend & token totals; returns 404 on cross-tenant access."""
    principal, caller_tenant = auth
    enforce_tenant_scope(principal, tenant_id)

    storage: StorageBundle = request.app.state.storage
    tenant = (
        caller_tenant
        if caller_tenant.tenant_id == tenant_id
        else await storage.tenants.get_tenant(tenant_id)
    )
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resource not found")

    month = _current_month()
    totals = await storage.quotas.get_monthly_totals(tenant_id, month)
    remaining = max(0.0, round(tenant.monthly_budget_usd - totals.spend_usd, 8))
    util_pct = (
        round((totals.spend_usd / tenant.monthly_budget_usd) * 100.0, 2)
        if tenant.monthly_budget_usd > 0
        else 100.0
    )
    return UsageSummary(
        tenant_id=tenant_id,
        month=month,
        request_count=totals.request_count,
        cache_hits=totals.cache_hits,
        prompt_tokens=totals.prompt_tokens,
        completion_tokens=totals.completion_tokens,
        total_tokens=totals.prompt_tokens + totals.completion_tokens,
        spend_usd=totals.spend_usd,
        monthly_budget_usd=tenant.monthly_budget_usd,
        remaining_budget_usd=remaining,
        budget_utilization_pct=util_pct,
    )


@router.post("/chat/completions", response_model=ChatCompletionResponse)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    auth: tuple[Principal, TenantRecord] = AuthenticatedTenant,
    x_simulate_primary_failure: str | None = Header(
        default=None,
        alias="X-Simulate-Primary-Failure",
    ),
    x_policygate_cache_control: str | None = Header(
        default=None,
        alias="X-PolicyGate-Cache-Control",
    ),
) -> ChatCompletionResponse:
    """Execute the strict 7-step enterprise governance and FinOps guardrails pipeline."""
    start = time.perf_counter()
    _principal, tenant = auth
    settings: Settings = request.app.state.settings
    storage: StorageBundle = request.app.state.storage
    limiter: TokenBucketLimiter = request.app.state.rate_limiter
    orchestrator: FailoverOrchestrator = request.app.state.orchestrator
    metrics: dict[str, float] = request.app.state.metrics
    correlation_id: str = getattr(request.state, "correlation_id", str(uuid.uuid4()))

    metrics["requests_total"] += 1

    # Step 2: Per-tenant token-bucket rate limiter
    decision = await limiter.check(tenant.tenant_id, tenant.rpm_limit)
    response.headers["X-RateLimit-Limit"] = str(decision.limit)
    response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
    if not decision.allowed:
        metrics["rate_limited_total"] += 1
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Tenant rate limit exceeded",
            headers={
                "Retry-After": str(decision.retry_after_seconds),
                "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0",
            },
        )

    # Step 3: Monthly USD budget cap (fail closed before invoking any upstream LLM)
    month = _current_month()
    totals = await storage.quotas.get_monthly_totals(tenant.tenant_id, month)
    if totals.spend_usd >= tenant.monthly_budget_usd:
        metrics["budget_blocked_total"] += 1
        raise HTTPException(
            status_code=settings.budget_exceeded_status,
            detail=(
                f"Tenant monthly budget of ${tenant.monthly_budget_usd:.2f} exhausted "
                f"(current spend: ${totals.spend_usd:.4f})"
            ),
        )

    # Step 4: Inbound PII & secret redaction (never log raw PII)
    clean_messages, redaction = redact_messages(body.messages)
    if redaction.pii_redacted:
        metrics["pii_redacted_total"] += 1

    # Step 5: Tenant-scoped normalized prompt cache lookup
    cacheable = (
        body.temperature == 0.0
        or (x_policygate_cache_control or "").lower() == "allow"
    ) and (x_policygate_cache_control or "").lower() != "no-cache"
    cache_key = _normalize_cache_key(
        tenant_id=tenant.tenant_id,
        model_tier=body.model_tier,
        messages=clean_messages,
        temperature=body.temperature,
    )

    if cacheable:
        cached = await storage.cache.get(cache_key)
        if cached is not None:
            metrics["cache_hits_total"] += 1
            latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
            await storage.quotas.record_usage(
                tenant_id=tenant.tenant_id,
                month=month,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                cache_hit=True,
            )
            audit_event = AuditEvent(
                timestamp=datetime.now(UTC).isoformat(),
                correlation_id=correlation_id,
                tenant_id=tenant.tenant_id,
                provider=cached.provider,
                model=cached.model,
                model_tier=body.model_tier,
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                cache_hit=True,
                failover_triggered=False,
                failover_ms=0.0,
                pii_redacted=redaction.pii_redacted,
                redaction_types=redaction.redaction_types,
                total_latency_ms=latency_ms,
                status_code=200,
            )
            background_tasks.add_task(_write_audit_safe, storage, audit_event)

            response.headers["X-PolicyGate-Cache"] = "HIT"
            response.headers["X-PolicyGate-Provider"] = cached.provider
            response.headers["X-PolicyGate-Failover"] = "false"
            return ChatCompletionResponse(
                id=f"pgcmpl-{uuid.uuid4().hex[:16]}",
                tenant_id=tenant.tenant_id,
                provider=cached.provider,
                model=cached.model,
                model_tier=body.model_tier,
                content=cached.content,
                usage=CompletionUsage(
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cost_usd=0.0,
                ),
                cache_hit=True,
                failover_triggered=False,
                failover_ms=0.0,
                pii_redacted=redaction.pii_redacted,
                redaction_types=redaction.redaction_types,
                latency_ms=latency_ms,
            )

    # Step 6: Cross-provider LLM router & failover orchestrator
    sim_code: int | None = None
    if x_simulate_primary_failure:
        try:
            sim_code = int(x_simulate_primary_failure.strip())
        except ValueError:
            sim_code = None

    try:
        result = await orchestrator.execute(
            model_tier=body.model_tier,
            messages=clean_messages,
            temperature=body.temperature,
            max_tokens=body.max_tokens,
            simulate_primary_failure=sim_code,
        )
    except ProviderError as exc:
        metrics["provider_errors_total"] += 1
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"All upstream LLM providers failed ({exc.provider}: {exc.status_code})",
        ) from exc

    prov_resp = result.response
    cost_usd = calculate_cost_usd(
        prov_resp.model,
        prov_resp.prompt_tokens,
        prov_resp.completion_tokens,
    )
    if result.failover_triggered:
        metrics["failovers_total"] += 1
    metrics["spend_usd_total"] += cost_usd

    # Populate tenant-scoped cache for future repeated prompts
    if cacheable:
        now_ts = time.time()
        await storage.cache.set(
            cache_key,
            CachedResponse(
                content=prov_resp.content,
                provider=prov_resp.provider,
                model=prov_resp.model,
                prompt_tokens=prov_resp.prompt_tokens,
                completion_tokens=prov_resp.completion_tokens,
                created_at=now_ts,
                expires_at=now_ts + settings.cache_ttl_seconds,
            ),
            settings.cache_ttl_seconds,
        )

    # Step 7: Atomic cost accounting & asynchronous immutable audit log
    await storage.quotas.record_usage(
        tenant_id=tenant.tenant_id,
        month=month,
        prompt_tokens=prov_resp.prompt_tokens,
        completion_tokens=prov_resp.completion_tokens,
        cost_usd=cost_usd,
        cache_hit=False,
    )

    latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
    audit_event = AuditEvent(
        timestamp=datetime.now(UTC).isoformat(),
        correlation_id=correlation_id,
        tenant_id=tenant.tenant_id,
        provider=prov_resp.provider,
        model=prov_resp.model,
        model_tier=body.model_tier,
        prompt_tokens=prov_resp.prompt_tokens,
        completion_tokens=prov_resp.completion_tokens,
        cost_usd=cost_usd,
        cache_hit=False,
        failover_triggered=result.failover_triggered,
        failover_ms=result.failover_ms,
        pii_redacted=redaction.pii_redacted,
        redaction_types=redaction.redaction_types,
        total_latency_ms=latency_ms,
        status_code=200,
    )
    background_tasks.add_task(_write_audit_safe, storage, audit_event)

    response.headers["X-PolicyGate-Cache"] = "MISS"
    response.headers["X-PolicyGate-Provider"] = prov_resp.provider
    response.headers["X-PolicyGate-Failover"] = "true" if result.failover_triggered else "false"
    if result.failover_triggered:
        response.headers["X-PolicyGate-Failover-Ms"] = f"{result.failover_ms:.2f}"

    return ChatCompletionResponse(
        id=f"pgcmpl-{uuid.uuid4().hex[:16]}",
        tenant_id=tenant.tenant_id,
        provider=prov_resp.provider,
        model=prov_resp.model,
        model_tier=body.model_tier,
        content=prov_resp.content,
        usage=CompletionUsage(
            prompt_tokens=prov_resp.prompt_tokens,
            completion_tokens=prov_resp.completion_tokens,
            total_tokens=prov_resp.prompt_tokens + prov_resp.completion_tokens,
            cost_usd=cost_usd,
        ),
        cache_hit=False,
        failover_triggered=result.failover_triggered,
        failover_ms=result.failover_ms,
        pii_redacted=redaction.pii_redacted,
        redaction_types=redaction.redaction_types,
        latency_ms=latency_ms,
    )


async def flush_audit_tasks() -> None:
    """Yield control to allow pending async tasks to complete cleanly."""
    await asyncio.sleep(0)
