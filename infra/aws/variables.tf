variable "region" {
  description = "AWS deployment region."
  type        = string
  default     = "us-east-1"
}

variable "env" {
  description = "Deployment environment label (e.g. dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "single_nat_gateway" {
  description = "Use 1 NAT Gateway (FinOps demo mode, ~$32/mo saved) vs. 2 Multi-AZ NAT Gateways (prod HA)."
  type        = bool
  default     = true
}

variable "enable_waf" {
  description = "Attach an AWS WAFv2 WebACL with IP rate-limiting rule to the public ALB."
  type        = bool
  default     = false
}

variable "waf_rate_limit" {
  description = "Maximum requests per 5-minute window per client IP when enable_waf = true."
  type        = number
  default     = 2000
}

variable "image_tag" {
  description = "Container image tag in ECR to deploy to ECS Fargate."
  type        = string
  default     = "latest"
}

variable "desired_count" {
  description = "Number of ECS Fargate tasks across 2 AZs."
  type        = number
  default     = 2
}

variable "provider_mode" {
  description = "PolicyGate upstream LLM mode: 'mock' ($0 demo/benchmark) or 'live' (Bedrock/Anthropic/OpenAI)."
  type        = string
  default     = "mock"
}

variable "primary_provider" {
  description = "Primary upstream LLM provider when provider_mode = 'live'."
  type        = string
  default     = "bedrock"
}

variable "secondary_provider" {
  description = "Secondary failover LLM provider when provider_mode = 'live'."
  type        = string
  default     = "openai"
}

variable "allow_chaos_headers" {
  description = "Allow deterministic X-Simulate-Primary-Failure header for chaos testing."
  type        = bool
  default     = true
}

variable "task_cpu" {
  description = "Fargate task CPU units (256 = 0.25 vCPU, 512 = 0.5 vCPU)."
  type        = number
  default     = 512
}

variable "task_memory" {
  description = "Fargate task memory in MiB."
  type        = number
  default     = 1024
}
