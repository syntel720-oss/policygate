# ADR-001: PolicyGate Cloud Architecture & Key Trade-Offs

- **Status:** Accepted
- **Date:** 2026-12-13
- **Context:** Enterprise engineering teams need governed, auditable, cost-controlled access to LLM providers (Anthropic Claude, Amazon Bedrock, OpenAI) without exposing PII, incurring runaway token bills, or suffering single-provider downtime.

---

## Decision 1: Amazon ECS Fargate vs. Amazon EKS

- **Decision:** Deploy PolicyGate on **ECS Fargate** (2 tasks across 2 AZs behind a public ALB).
- **Rationale:**
  - Zero Kubernetes control-plane fee (\$73/mo saved immediately vs. EKS) and zero node-group AMI patching, Karpenter/Cluster Autoscaler tuning, or CNI plugin maintenance.
  - Native `awsvpc` task networking gives each task its own ENI and least-privilege Security Group, while native Secrets Manager injection and IAM Task Roles isolate control-plane (`ExecutionRole`) from data-plane (`TaskRole`) permissions.
  - Built-in rolling deployments with `deployment_circuit_breaker` provide automatic rollback on failed `/health` checks.
- **When to switch to EKS:** Once the platform grows beyond a focused gateway team to 15+ polyglot microservices requiring service-mesh mTLS (Istio/Linkerd), custom GPU inference operators, or multi-cloud portability.

---

## Decision 2: S3 & DynamoDB Gateway VPC Endpoints vs. Routing Through NAT Gateway

- **Decision:** Attach **Gateway VPC Endpoints** for `s3` and `dynamodb` directly to both private route tables (`infra/aws/network.tf`).
- **Rationale:**
  - Gateway Endpoints are **\$0/hour and \$0/GB** for data processing, compared to **\$0.045/GB** through an AWS NAT Gateway.
  - Every request touches DynamoDB (tenant auth/quota check, TTL prompt cache lookup, atomic spend increment) and writes an immutable JSON audit record to S3. Routing all three over Gateway Endpoints keeps sensitive internal governance traffic strictly inside the AWS private backbone while eliminating NAT data-processing costs on the hottest paths.
  - NAT Gateway is reserved exclusively for outbound HTTPS calls to external LLM APIs (Anthropic / OpenAI) and ECR/Secrets Manager bootstrap traffic.

---

## Decision 3: DynamoDB TTL vs. Amazon ElastiCache Redis for Prompt Caching

- **Decision:** Use **DynamoDB (`PAY_PER_REQUEST` + native TTL)** in AWS (`infra/aws/storage.tf`), while keeping a pluggable `CacheStore` interface (`app/storage/interfaces.py`) that supports Redis locally (`docker-compose.yml`).
- **Rationale:**
  - **FinOps at low/bursty volume:** DynamoDB On-Demand costs **\$0 when idle** and pennies per 100K cache reads, whereas a Multi-AZ ElastiCache Redis cluster starts around **\$25–\$60+/mo** even at zero traffic.
  - **Latency context:** Upstream LLM completions take 400–2,500 ms. A 5–10 ms DynamoDB cache hit vs. a 1 ms Redis cache hit is imperceptible to callers, yet eliminates an entire stateful cluster to patch, resize, and secure.
  - **When to switch to ElastiCache / Valkey:** Sustained traffic >500–1,000 req/s with >50% cache hit ratio where DynamoDB RCU/WCU spend crosses the break-even cost of a managed Redis node (roughly ~15–20M cache operations/month).

---

## Decision 4: Single NAT Gateway vs. Multi-AZ NAT Gateways + IAM OIDC vs. Static Keys

- **Decision:** Expose a `var.single_nat_gateway` toggle (`default = true` for low-cost demo/dev, `false` for Multi-AZ production HA) and enforce **GitHub Actions OIDC** (`infra/bootstrap/main.tf`) with zero static IAM access keys.
- **Rationale:**
  - **NAT Cost vs. HA:** One NAT Gateway costs ~\$32.85/mo; two cost ~\$65.70/mo. In `dev`/demo mode, `single_nat_gateway = true` cuts idle VPC spend in half while preserving identical private-subnet security posture. In `prod`, setting `single_nat_gateway = false` eliminates cross-AZ egress charges and single-AZ NAT blast radius.
  - **OIDC vs. Static Keys:** Long-lived `AWS_ACCESS_KEY_ID` secrets in CI are the #1 cloud credential leak vector. GitHub OIDC issues short-lived STS tokens scoped strictly to `repo:<org>/policygate` (`main`, PRs, and environments), eliminating key rotation overhead completely.
