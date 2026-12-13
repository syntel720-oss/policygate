terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # Native S3 state locking (Terraform >= 1.10): zero DynamoDB lock table required.
  # Pass bucket/key/region via -backend-config flags in CI or local init.
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project     = "policygate"
      Environment = var.env
      ManagedBy   = "terraform"
    }
  }
}
