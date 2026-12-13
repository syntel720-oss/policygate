variable "aws_region" {
  description = "AWS region for the Terraform remote state bucket."
  type        = string
  default     = "us-east-1"
}

variable "github_org" {
  description = "GitHub organization or username owning the policygate repository."
  type        = string
}

variable "github_repo" {
  description = "GitHub repository name (without org prefix)."
  type        = string
  default     = "policygate"
}

variable "state_bucket_name" {
  description = "Optional custom S3 state bucket name. Leave empty for account-scoped default."
  type        = string
  default     = ""
}

variable "create_oidc_provider" {
  description = "Set false if your AWS account already has the GitHub OIDC provider registered."
  type        = bool
  default     = true
}
