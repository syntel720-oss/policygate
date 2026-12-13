# PolicyGate — Multi-Tenant Enterprise AI Governance & FinOps Gateway

**PolicyGate** is a production-grade, AWS-hosted multi-tenant reverse proxy that sits between internal engineering teams and upstream LLM providers (Anthropic Claude, Amazon Bedrock, OpenAI) to solve the four blockers Security and Finance raise against enterprise AI rollouts:

1. **PII & Secret Leakage:** Deterministic inbound redaction (SSNs, emails, phone numbers, Luhn-validated credit cards, AWS `AKIA...` keys, and Bearer/API tokens) *before* any payload leaves the VPC—recording audit metadata with zero raw PII logged.
2. **Runaway Token Spend:** Per-tenant token-bucket rate limits (`429` + `Retry-After`), fail-closed monthly USD budget caps (`402 Payment Required`), and tenant-isolated normalized prompt caching (`X-PolicyGate-Cache: HIT`, `$0.00` cost).
3. **Missing Compliance Audit Trails:** Immutable, Hive-partitioned JSON audit records written asynchronously to an SSE-KMS encrypted S3 bucket (`s3://<bucket>/audit/year=YYYY/month=MM/day=DD/<uuid>.json`) with automated 90-day Glacier Instant Retrieval tiering and 365-day lifecycle expiry.
4. **Single-Provider Outages:** Automated Primary → Secondary LLM failover with bounded exponential backoff + jitter on `429`/`5xx`, deterministically verifiable via `X-Simulate-Primary-Failure`.

---

## Architecture (`infra/aws/` & `docs/architecture.mmd`)

```mermaid
flowchart TB
    Client["Internal Engineering Teams<br/>(Tenant JWT / Argon2 API Key)"]
    WAF["Optional AWS WAFv2<br/>(IP Rate Limiting)"]
    ALB["Public Application Load Balancer<br/>(2 Public Subnets · /health)"]

    subgraph VPC["AWS VPC 10.0.0.0/16 (2 Availability Zones)"]
        subgraph PubSub["Public Subnets (AZ-a, AZ-b)"]
            ALB
            NAT["NAT Gateway<br/>(1 Demo / 2 Prod HA)"]
        end

        subgraph PrivSub["Private Subnets (AZ-a, AZ-b · No Public IPs)"]
            ECS1["ECS Fargate Task 1<br/>FastAPI Gateway :8000"]
            ECS2["ECS Fargate Task 2<br/>FastAPI Gateway :8000"]
        end

        S3EP["S3 Gateway VPC Endpoint<br/>($0 NAT Egress)"]
        DDBEP["DynamoDB Gateway VPC Endpoint<br/>($0 NAT Egress)"]
    end

    subgraph AWSData["AWS Managed Data & Security Plane"]
        DDB["DynamoDB Tables (On-Demand)<br/>Tenants · Atomic Quotas · TTL Cache"]
        S3["S3 Audit Bucket (SSE-KMS)<br/>Hive-Partitioned JSON · 90d Glacier IR"]
        SM["AWS Secrets Manager<br/>JWT & Platform Admin Keys"]
        CW["CloudWatch Logs (14d)<br/>Dashboard & 5XX/p95 Alarms"]
    end

    subgraph LLMs["Upstream LLM Providers (Auto-Failover)"]
        Primary["Primary: Anthropic Claude / Amazon Bedrock"]
        Secondary["Secondary: OpenAI / Backup Bedrock Model"]
    end

    Client --> WAF --> ALB
    ALB -->|"SG: Port 8000 Only"| ECS1
    ALB -->|"SG: Port 8000 Only"| ECS2

    ECS1 --> DDBEP --> DDB
    ECS2 --> DDBEP
    ECS1 --> S3EP --> S3
    ECS2 --> S3EP

    ECS1 --> NAT --> Primary
    ECS2 --> NAT --> Secondary
    ECS1 -.->|"Task Execution Role"| SM
    ECS1 -.->|"Structured JSON"| CW
```

### Architecture & FinOps Deep Dives
- **Architecture Decision Record:** [`docs/ADR-001-architecture.md`](docs/ADR-001-architecture.md) (ECS Fargate vs. EKS, Gateway Endpoints vs. NAT, DynamoDB TTL vs. ElastiCache Redis, Single vs. Multi-AZ NAT + GitHub OIDC).
- **AWS Monthly TCO & ROI Model:** [`docs/tco-model.md`](docs/tco-model.md) (100K vs. 1M req/mo infra + LLM spend with 35–40% cache hit savings).

---

## 7-Step Request Guardrails Pipeline (`POST /v1/chat/completions`)

1. **Authenticate & Scope:** Verify tenant-scoped JWT (`Authorization: Bearer`) or Argon2id-hashed API key (`X-API-Key`). Cross-tenant reads on `GET /v1/usage/{tenant_id}` return `404` (never `403`, preventing tenant enumeration).
2. **Token-Bucket Rate Limit:** Per-tenant RPM limit returning `429 Too Many Requests` + `Retry-After` and `X-RateLimit-Remaining`.
3. **Fail-Closed Budget Check:** Reject requests with `402` (configurable to `429`) before invoking any LLM once `spend_usd >= monthly_budget_usd`.
4. **Inbound PII & Secret Redaction:** Scrub SSNs, emails, phones, Luhn-validated credit cards, AWS keys, and API tokens into typed placeholders (`[REDACTED_SSN]`, etc.).
5. **Tenant-Isolated Prompt Cache:** SHA-256 key over `(tenant_id, model_tier, normalized_messages, temperature)`—never shared across tenants. Cache hits return `X-PolicyGate-Cache: HIT` at `$0.00`.
6. **Cross-Provider Failover Router:** Bounded exponential backoff + jitter on `429`/`5xx`, seamlessly failing over from Primary to Secondary (`X-PolicyGate-Failover: true`, `X-PolicyGate-Failover-Ms`).
7. **Atomic FinOps Accounting & Immutable Audit Log:** Atomically increment tenant monthly spend/tokens and asynchronously ship a zero-PII JSON audit event to S3 (or date-partitioned JSONL locally).

---

## 5-Minute Local Quickstart ($0 API Spend)

### Option A: Python (Mock Mode)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env

# Run lint, typecheck, and >=85% coverage test suite
ruff check app tests benchmarks
mypy app
pytest --cov=app --cov-fail-under=85

# Start local gateway in deterministic mock mode
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### Option B: Docker Compose (PolicyGate + Redis)
```bash
docker compose up --build
curl -s http://127.0.0.1:8000/health
```

### Run the Reproducible Benchmark & Chaos Suite
```bash
python benchmarks/run_benchmarks.py \
  --base-url http://127.0.0.1:8000 \
  --env local-uvicorn \
  --requests 500 \
  --concurrency 20
```

---

## Verified Benchmark & Chaos Results

Full raw output and methodology live in [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md).

### Local Measured Run (`local-uvicorn`, `PROVIDER_MODE=mock`)

| Benchmark | Metric | Measured Result |
| --- | --- | ---: |
| **Throughput (500 reqs @ c=20)** | Sustained throughput / error rate | **561.33 req/s** / **0.0% errors** |
| **Proxy Latency** | E2E p50 / p95 / p99 | **29.16 ms / 73.28 ms / 96.40 ms** |
| **FinOps Prompt Cache (200 reqs)** | Cache hit rate / LLM spend reduction | **37.5%** / **38.64% saved** |
| **Chaos Failover (100 × `429`)** | Success rate / dropped requests | **100.0%** / **0 dropped** |
| **Chaos Failover Latency** | Median (p50) / Tail (p95) | **65.13 ms / 80.05 ms** |

### Live AWS ECS Fargate Run (`aws-fargate`)

| Benchmark | Metric | Measured Result |
| --- | --- | ---: |
| **Throughput** | Sustained req/s & p95 overhead | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |
| **Cache FinOps** | Cache hit rate & % spend reduction | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |
| **Chaos Failover** | Success rate & p95 failover latency | `[RUN BENCHMARK AGAINST AWS ALB TO POPULATE]` |

---

## AWS Deployment & Zero-Cost Teardown (GitHub Actions OIDC)

PolicyGate uses **zero static AWS keys**. Authentication uses short-lived STS credentials issued via GitHub OIDC (`infra/bootstrap/`) and Terraform >= 1.10 native S3 state locking (`use_lockfile = true`).

1. **Bootstrap once:** Apply `infra/bootstrap/` to create the encrypted S3 state bucket, GitHub OIDC provider, and scoped deploy IAM role.
2. **Configure GitHub Secrets:** Add `AWS_DEPLOY_ROLE_ARN` and `TF_STATE_BUCKET` from bootstrap outputs to your GitHub repo secrets.
3. **Deploy:** Push to `main` (or trigger `.github/workflows/deploy.yml`). It builds/pushes to ECR, applies `infra/aws/`, and smoke-tests `http://<alb_dns_name>/health`.
4. **Teardown ($0 idle cost):** Trigger `.github/workflows/destroy.yml` (type `DESTROY`) or run `terraform -chdir=infra/aws destroy`.
