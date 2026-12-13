"""Primary -> Secondary LLM failover orchestrator with bounded backoff, jitter, and chaos hooks."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from typing import Literal

from app.auth.models import ChatMessage
from app.gateway.providers import LLMProvider, ProviderError, ProviderResponse

_logger = logging.getLogger("policygate.failover")


@dataclass(frozen=True)
class ModelRouting:
    """Maps normalized PolicyGate tiers to primary and secondary upstream model IDs."""

    primary_fast: str
    primary_balanced: str
    secondary_fast: str
    secondary_balanced: str

    def resolve(self, tier: Literal["fast", "balanced"], *, is_primary: bool) -> str:
        if is_primary:
            return self.primary_fast if tier == "fast" else self.primary_balanced
        return self.secondary_fast if tier == "fast" else self.secondary_balanced


@dataclass(frozen=True)
class FailoverResult:
    """Provider response enriched with resilience and failover telemetry."""

    response: ProviderResponse
    failover_triggered: bool
    failover_ms: float
    primary_attempts: int


class FailoverOrchestrator:
    """Executes Primary LLM calls with bounded backoff + jitter, failing over cleanly."""

    def __init__(
        self,
        *,
        primary: LLMProvider,
        secondary: LLMProvider,
        routing: ModelRouting,
        max_retries: int = 2,
        base_delay_ms: int = 25,
        allow_chaos_headers: bool = True,
    ) -> None:
        self.primary = primary
        self.secondary = secondary
        self.routing = routing
        self.max_retries = max(0, max_retries)
        self.base_delay_ms = max(1, base_delay_ms)
        self.allow_chaos_headers = allow_chaos_headers

    async def execute(
        self,
        *,
        model_tier: Literal["fast", "balanced"],
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
        simulate_primary_failure: int | None = None,
    ) -> FailoverResult:
        primary_model = self.routing.resolve(model_tier, is_primary=True)
        secondary_model = self.routing.resolve(model_tier, is_primary=False)

        attempts = 0
        last_error: ProviderError | None = None
        failover_start: float | None = None

        for attempt in range(self.max_retries + 1):
            attempts += 1
            try:
                if self.allow_chaos_headers and simulate_primary_failure in (429, 500, 502, 503):
                    raise ProviderError(
                        f"Simulated primary failure ({simulate_primary_failure})",
                        provider=self.primary.name,
                        status_code=simulate_primary_failure,
                        retryable=True,
                    )
                resp = await self.primary.complete(
                    model=primary_model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                return FailoverResult(
                    response=resp,
                    failover_triggered=False,
                    failover_ms=0.0,
                    primary_attempts=attempts,
                )
            except ProviderError as exc:
                last_error = exc
                if failover_start is None:
                    failover_start = time.perf_counter()
                if not exc.retryable:
                    break
                if attempt < self.max_retries:
                    # Bounded exponential backoff with full jitter
                    cap_ms = self.base_delay_ms * (2**attempt)
                    sleep_ms = random.uniform(cap_ms * 0.4, cap_ms)  # noqa: S311
                    await asyncio.sleep(sleep_ms / 1000.0)

        _logger.warning(
            "primary_provider_failover",
            extra={
                "extra_fields": {
                    "primary_provider": self.primary.name,
                    "secondary_provider": self.secondary.name,
                    "primary_attempts": attempts,
                    "error_status": last_error.status_code if last_error else 503,
                }
            },
        )

        # Automatic failover to Secondary provider
        fallback_resp = await self.secondary.complete(
            model=secondary_model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        elapsed_ms = (
            round((time.perf_counter() - failover_start) * 1000.0, 2)
            if failover_start is not None
            else 0.0
        )
        return FailoverResult(
            response=fallback_resp,
            failover_triggered=True,
            failover_ms=elapsed_ms,
            primary_attempts=attempts,
        )
