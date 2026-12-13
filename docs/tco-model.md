# PolicyGate AWS Monthly TCO & FinOps ROI Model

> **Region baseline:** `us-east-1` on-demand list pricing (2026).
> **Assumed average LLM request:** 600 input tokens + 300 output tokens on `claude-sonnet-4-6` (\$3.00 / 1M input, \$15.00 / 1M output → **\$0.0063 per uncached request**).

---

## 1. AWS Infrastructure Monthly Cost Breakdown

| Component | Configuration | 100K req/mo (Demo: 1 NAT) | 1M req/mo (Prod HA: 2 NAT + WAF) |
| --- | --- | ---: | ---: |
| **ECS Fargate Compute** | 2 tasks × 0.5 vCPU / 1 GB RAM (730h) | \$35.80 | \$35.80 *(scales to 4 tasks at peak: ~\$54)* |
| **Application Load Balancer** | 1 ALB + LCU usage | \$18.20 | \$24.50 |
| **NAT Gateway** | 1 NAT (`single_nat_gateway=true`) vs. 2 NATs | \$32.85 | \$65.70 |
| **S3 & DynamoDB Gateway Endpoints** | Private backbone routing (`network.tf`) | **\$0.00** | **\$0.00** |
| **DynamoDB (`PAY_PER_REQUEST`)** | Tenants + Quotas + TTL Cache (~3–4 R/W per req) | \$0.45 | \$4.50 |
| **S3 Audit Bucket (SSE-KMS)** | ~1 KB JSON/req + KMS key (\$1/mo) | \$1.05 | \$1.40 |
| **CloudWatch Logs & Alarms** | 14-day retention + 2 alarms + 1 dashboard | \$3.50 | \$8.50 |
| **Secrets Manager** | 1 runtime secret | \$0.40 | \$0.40 |
| **AWS WAFv2 (Optional)** | Off in dev; 1 WebACL + 1 rate rule in prod | \$0.00 | \$6.60 |
| **Total Monthly AWS Infra** | | **~\$92.25/mo** | **~\$165.60/mo** |

> **FinOps Teardown Note:** Running `terraform destroy` (or the `destroy.yml` workflow) reduces idle AWS demo infrastructure cost to **\$0.00/mo** (only pennies/month for the remote S3 state file).

---

## 2. Combined LLM + Infrastructure TCO (With vs. Without Prompt Caching)

Enterprise internal engineering workloads (SQL templates, runbooks, policy lookups, standardized PR/ticket summaries) typically exhibit **30–40% repeated normalized prompts**.

| Monthly Volume | Uncached LLM Spend | Infra Spend | Total Without Cache | Cache Hit Rate | Cached LLM Spend | Total With PolicyGate | Net Monthly Savings |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **100K req/mo** | \$630.00 | \$92.25 | \$722.25 | **35%** | \$409.50 | **\$501.75** | **+\$220.50/mo (30.5%)** |
| **1M req/mo** | \$6,300.00 | \$165.60 | \$6,465.60 | **35%** | \$4,095.00 | **\$4,260.60** | **+\$2,205.00/mo (34.1%)** |
| **1M req/mo (High Reuse)** | \$6,300.00 | \$165.60 | \$6,465.60 | **40%** | \$3,780.00 | **\$3,945.60** | **+\$2,520.00/mo (39.0%)** |

### Executive Takeaway
- At **100K requests/month**, PolicyGate's tenant-scoped prompt cache pays for the entire AWS Fargate + ALB + NAT infrastructure **2.4× over** while adding PII redaction, per-team hard budget caps, immutable S3 audit logs, and automated cross-provider failover.
- At **1M requests/month**, Gateway VPC Endpoints eliminate ~\$15–\$30/mo in NAT processing charges and caching cuts total AI + infra spend by **\$2,200–\$2,500+/month**.
