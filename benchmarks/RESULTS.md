# PolicyGate Verified Benchmark & Chaos Results

> **Integrity Guarantee:** Every number below is generated directly by
> `benchmarks/run_benchmarks.py` against a live running PolicyGate instance.
> AWS Fargate cells remain placeholders until executed against a live AWS ALB.

## Latest Measured Run (`local-uvicorn`)

- **Timestamp (UTC):** `2026-12-13T22:49:14.231892+00:00`
- **Target URL:** `http://127.0.0.1:18181`
- **Environment:** `local-uvicorn`

### 1. Throughput & Proxy Overhead (500 reqs @ c=20)

| Metric | Measured Value |
| --- | ---: |
| Sustained Throughput | **561.33 req/s** |
| Error Rate | **0.0%** |
| End-to-End Latency (p50 / p95 / p99) | **29.16 ms / 73.28 ms / 96.4 ms** |
| Estimated Proxy Overhead (p50 / p95 / p99) | **21.16 ms / 65.28 ms / 88.4 ms** |

### 2. FinOps Prompt Cache Savings (200 mixed enterprise prompts)

| Metric | Measured Value |
| --- | ---: |
| Cache Hit Rate | **37.5%** (75/200 hits) |
| Uncached Baseline Cost | **$0.334842** |
| Cached Actual Cost | **$0.205467** |
| Measured LLM Spend Reduction | **38.64%** |

### 3. Chaos Failover Resilience (100 Primary 429 failures injected)

| Metric | Measured Value |
| --- | ---: |
| Failover Success Rate | **100.0%** (0 dropped) |
| Median Failover Latency (p50) | **65.13 ms** |
| Tail Failover Latency (p95) | **80.05 ms** |

---

## Live AWS ECS Fargate Run (`aws-fargate`)

| Benchmark | Metric | Measured Value |
| --- | --- | --- |
| Throughput | Sustained req/s & p95 overhead | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |
| Cache FinOps | Cache hit rate & % spend reduction | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |
| Chaos Failover | Success rate & p95 failover latency | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |

### Raw JSON Snapshot (`local-uvicorn`)

```json
{
  "timestamp": "2026-12-13T22:49:14.231892+00:00",
  "environment": "local-uvicorn",
  "target_url": "http://127.0.0.1:18181",
  "throughput": {
    "total_requests": 500,
    "concurrency": 20,
    "duration_s": 0.891,
    "rps": 561.33,
    "error_rate_pct": 0.0,
    "e2e_p50_ms": 29.16,
    "e2e_p95_ms": 73.28,
    "e2e_p99_ms": 96.4,
    "proxy_overhead_p50_ms": 21.16,
    "proxy_overhead_p95_ms": 65.28,
    "proxy_overhead_p99_ms": 88.4
  },
  "cache_finops": {
    "total_requests": 200,
    "cache_hits": 75,
    "cache_hit_rate_pct": 37.5,
    "baseline_cost_usd": 0.334842,
    "cached_cost_usd": 0.205467,
    "spend_reduction_pct": 38.64
  },
  "chaos_failover": {
    "total_requests": 100,
    "succeeded": 100,
    "dropped_requests": 0,
    "failover_success_rate_pct": 100.0,
    "failover_p50_ms": 65.13,
    "failover_p95_ms": 80.05
  }
}
```
