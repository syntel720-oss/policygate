#!/usr/bin/env python3
"""Reproducible async benchmark and chaos engineering harness for PolicyGate.

Runs cleanly against both http://localhost:8000 (local/Docker) and a live AWS ALB URL.
Outputs a Markdown summary table and updates benchmarks/RESULTS.md with real measured runs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 2)


async def _provision_tenants(
    client: httpx.AsyncClient,
    admin_key: str,
    count: int,
    run_id: str,
) -> list[dict[str, str]]:
    tenants: list[dict[str, str]] = []
    for i in range(count):
        tid = f"bench-{run_id}-{i}"
        resp = await client.post(
            "/v1/tenants",
            headers={"X-Admin-Key": admin_key},
            json={
                "tenant_id": tid,
                "name": f"Benchmark Tenant {i}",
                "rpm_limit": 50_000,
                "monthly_budget_usd": 5000.0,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        tok = await client.post(
            "/v1/auth/token",
            json={"tenant_id": tid, "api_key": data["api_key"]},
        )
        tok.raise_for_status()
        tenants.append({"tenant_id": tid, "jwt": tok.json()["access_token"]})
    return tenants


async def run_throughput_benchmark(
    client: httpx.AsyncClient,
    tenants: list[dict[str, str]],
    total_requests: int,
    concurrency: int,
    mock_provider_ms: float,
) -> dict[str, Any]:
    """Benchmark 1: Sustained req/s, proxy overhead p50/p95/p99, and error rate."""
    sem = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    overheads: list[float] = []
    errors = 0

    async def _one(idx: int) -> None:
        nonlocal errors
        tenant = tenants[idx % len(tenants)]
        async with sem:
            t0 = time.perf_counter()
            try:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {tenant['jwt']}",
                        "X-PolicyGate-Cache-Control": "no-cache",
                    },
                    json={
                        "model_tier": "fast",
                        "temperature": 0.2,
                        "messages": [
                            {
                                "role": "user",
                                "content": f"Throughput benchmark unique prompt #{idx}",
                            }
                        ],
                    },
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if resp.status_code == 200:
                    latencies.append(elapsed_ms)
                    overheads.append(max(0.0, elapsed_ms - mock_provider_ms))
                else:
                    errors += 1
            except httpx.HTTPError:
                errors += 1

    wall_start = time.perf_counter()
    await asyncio.gather(*[_one(i) for i in range(total_requests)])
    wall_s = max(0.001, time.perf_counter() - wall_start)

    return {
        "total_requests": total_requests,
        "concurrency": concurrency,
        "duration_s": round(wall_s, 3),
        "rps": round(total_requests / wall_s, 2),
        "error_rate_pct": round((errors / max(1, total_requests)) * 100.0, 3),
        "e2e_p50_ms": _percentile(latencies, 50),
        "e2e_p95_ms": _percentile(latencies, 95),
        "e2e_p99_ms": _percentile(latencies, 99),
        "proxy_overhead_p50_ms": _percentile(overheads, 50),
        "proxy_overhead_p95_ms": _percentile(overheads, 95),
        "proxy_overhead_p99_ms": _percentile(overheads, 99),
    }


async def run_cache_finops_benchmark(
    client: httpx.AsyncClient,
    tenant: dict[str, str],
    total_requests: int = 200,
    repeat_ratio: float = 0.40,
) -> dict[str, Any]:
    """Benchmark 2: Replay 40% repeated / 60% unique enterprise workload and measure USD savings."""
    repeated_pool = [
        "Summarize our SOC 2 incident response checklist in 3 bullet points.",
        "What are the IAM least-privilege rules for ECS Fargate task roles?",
        "Draft a concise customer email explaining scheduled maintenance.",
        "Explain the difference between S3 Gateway Endpoints and Interface Endpoints.",
        "Provide a SQL query template for daily FinOps token spend by team.",
    ]
    n_repeated = int(total_requests * repeat_ratio)
    n_unique = total_requests - n_repeated

    # Build deterministic mixed workload (seed repeated prompts first, then interleave)
    prompts: list[str] = []
    for i in range(n_repeated):
        prompts.append(repeated_pool[i % len(repeated_pool)])
    for j in range(n_unique):
        prompts.append(f"Unique enterprise engineering analysis ticket #{j}-{uuid.uuid4().hex[:8]}")

    hits = 0
    cached_cost_usd = 0.0
    baseline_cost_usd = 0.0
    sample_miss_cost = 0.0

    for prompt in prompts:
        resp = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tenant['jwt']}"},
            json={
                "model_tier": "balanced",
                "temperature": 0.0,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        resp.raise_for_status()
        body = resp.json()
        cost = float(body["usage"]["cost_usd"])
        if body["cache_hit"]:
            hits += 1
            baseline_cost_usd += sample_miss_cost
        else:
            cached_cost_usd += cost
            baseline_cost_usd += cost
            if sample_miss_cost == 0.0:
                sample_miss_cost = cost

    hit_rate_pct = round((hits / max(1, total_requests)) * 100.0, 2)
    savings_pct = (
        round(((baseline_cost_usd - cached_cost_usd) / baseline_cost_usd) * 100.0, 2)
        if baseline_cost_usd > 0
        else 0.0
    )
    return {
        "total_requests": total_requests,
        "cache_hits": hits,
        "cache_hit_rate_pct": hit_rate_pct,
        "baseline_cost_usd": round(baseline_cost_usd, 6),
        "cached_cost_usd": round(cached_cost_usd, 6),
        "spend_reduction_pct": savings_pct,
    }


async def run_chaos_failover_benchmark(
    client: httpx.AsyncClient,
    tenant: dict[str, str],
    total_requests: int = 100,
    concurrency: int = 10,
) -> dict[str, Any]:
    """Benchmark 3: Inject Primary 429 failures and verify 0 dropped requests & failover latency."""
    sem = asyncio.Semaphore(concurrency)
    failover_latencies: list[float] = []
    succeeded = 0
    failed = 0

    async def _one(idx: int) -> None:
        nonlocal succeeded, failed
        async with sem:
            try:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {tenant['jwt']}",
                        "X-Simulate-Primary-Failure": "429",
                        "X-PolicyGate-Cache-Control": "no-cache",
                    },
                    json={
                        "model_tier": "fast",
                        "messages": [{"role": "user", "content": f"Chaos failover test #{idx}"}],
                    },
                )
                if resp.status_code == 200 and resp.headers.get("X-PolicyGate-Failover") == "true":
                    succeeded += 1
                    failover_latencies.append(
                        float(resp.headers.get("X-PolicyGate-Failover-Ms", "0.0"))
                    )
                else:
                    failed += 1
            except httpx.HTTPError:
                failed += 1

    await asyncio.gather(*[_one(i) for i in range(total_requests)])
    success_rate = round((succeeded / max(1, total_requests)) * 100.0, 2)
    median_ms = round(statistics.median(failover_latencies), 2) if failover_latencies else 0.0
    return {
        "total_requests": total_requests,
        "succeeded": succeeded,
        "dropped_requests": failed,
        "failover_success_rate_pct": success_rate,
        "failover_p50_ms": median_ms,
        "failover_p95_ms": _percentile(failover_latencies, 95),
    }


def render_markdown(report: dict[str, Any]) -> str:
    tp = report["throughput"]
    ca = report["cache_finops"]
    ch = report["chaos_failover"]
    env = report["environment"]
    ts = report["timestamp"]
    url = report["target_url"]

    e2e_lat = f"{tp['e2e_p50_ms']} ms / {tp['e2e_p95_ms']} ms / {tp['e2e_p99_ms']} ms"
    ovh_lat = (
        f"{tp['proxy_overhead_p50_ms']} ms / "
        f"{tp['proxy_overhead_p95_ms']} ms / "
        f"{tp['proxy_overhead_p99_ms']} ms"
    )
    placeholder = "`[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]`"

    lines = [
        "# PolicyGate Verified Benchmark & Chaos Results",
        "",
        "> **Integrity Guarantee:** Every number below is generated directly by",
        "> `benchmarks/run_benchmarks.py` against a live running PolicyGate instance.",
        "> AWS Fargate cells remain placeholders until executed against a live AWS ALB.",
        "",
        f"## Latest Measured Run (`{env}`)",
        "",
        f"- **Timestamp (UTC):** `{ts}`",
        f"- **Target URL:** `{url}`",
        f"- **Environment:** `{env}`",
        "",
        f"### 1. Throughput & Proxy Overhead ({tp['total_requests']} reqs @ c={tp['concurrency']})",
        "",
        "| Metric | Measured Value |",
        "| --- | ---: |",
        f"| Sustained Throughput | **{tp['rps']} req/s** |",
        f"| Error Rate | **{tp['error_rate_pct']}%** |",
        f"| End-to-End Latency (p50 / p95 / p99) | **{e2e_lat}** |",
        f"| Estimated Proxy Overhead (p50 / p95 / p99) | **{ovh_lat}** |",
        "",
        f"### 2. FinOps Prompt Cache Savings ({ca['total_requests']} mixed enterprise prompts)",
        "",
        "| Metric | Measured Value |",
        "| --- | ---: |",
        f"| Cache Hit Rate | **{ca['cache_hit_rate_pct']}%** "
        f"({ca['cache_hits']}/{ca['total_requests']} hits) |",
        f"| Uncached Baseline Cost | **${ca['baseline_cost_usd']:.6f}** |",
        f"| Cached Actual Cost | **${ca['cached_cost_usd']:.6f}** |",
        f"| Measured LLM Spend Reduction | **{ca['spend_reduction_pct']}%** |",
        "",
        f"### 3. Chaos Failover Resilience ({ch['total_requests']} Primary 429 failures injected)",
        "",
        "| Metric | Measured Value |",
        "| --- | ---: |",
        f"| Failover Success Rate | **{ch['failover_success_rate_pct']}%** "
        f"({ch['dropped_requests']} dropped) |",
        f"| Median Failover Latency (p50) | **{ch['failover_p50_ms']} ms** |",
        f"| Tail Failover Latency (p95) | **{ch['failover_p95_ms']} ms** |",
        "",
        "---",
        "",
        "## Live AWS ECS Fargate Run (`aws-fargate`)",
        "",
        "| Benchmark | Metric | Measured Value |",
        "| --- | --- | --- |",
        f"| Throughput | Sustained req/s & p95 overhead | {placeholder} |",
        f"| Cache FinOps | Cache hit rate & % spend reduction | {placeholder} |",
        f"| Chaos Failover | Success rate & p95 failover latency | {placeholder} |",
        "",
        f"### Raw JSON Snapshot (`{env}`)",
        "",
        "```json",
        json.dumps(report, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Run PolicyGate async benchmarks and chaos tests.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Target PolicyGate URL")
    parser.add_argument(
        "--admin-key",
        default="local-platform-admin-bootstrap-key-change-me",
        help="Platform admin key for creating benchmark tenants",
    )
    parser.add_argument("--env", default="local-uvicorn", help="Environment label for RESULTS.md")
    parser.add_argument("--requests", type=int, default=500, help="Throughput request count")
    parser.add_argument("--concurrency", type=int, default=20, help="Concurrent clients")
    parser.add_argument("--cache-requests", type=int, default=200, help="Cache workload requests")
    parser.add_argument("--chaos-requests", type=int, default=100, help="Chaos failover requests")
    parser.add_argument("--mock-latency-ms", type=float, default=8.0, help="Upstream mock latency")
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parent / "RESULTS.md"),
        help="Path to write Markdown + JSON results",
    )
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:6]
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30.0) as client:
        health = await client.get("/health")
        health.raise_for_status()

        tenants = await _provision_tenants(client, args.admin_key, count=3, run_id=run_id)
        throughput = await run_throughput_benchmark(
            client,
            tenants=tenants,
            total_requests=args.requests,
            concurrency=args.concurrency,
            mock_provider_ms=args.mock_latency_ms,
        )
        cache_finops = await run_cache_finops_benchmark(
            client,
            tenant=tenants[0],
            total_requests=args.cache_requests,
        )
        chaos_failover = await run_chaos_failover_benchmark(
            client,
            tenant=tenants[1],
            total_requests=args.chaos_requests,
        )

    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "environment": args.env,
        "target_url": args.base_url,
        "throughput": throughput,
        "cache_finops": cache_finops,
        "chaos_failover": chaos_failover,
    }
    md = render_markdown(report)
    Path(args.output).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    asyncio.run(main())
