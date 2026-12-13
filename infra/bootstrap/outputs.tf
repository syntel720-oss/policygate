output "tfstate_bucket_name" {
  description = "Remote S3 bucket name for Terraform state (set as GitHub Actions secret TF_STATE_BUCKET)."
  value       = aws_s3_bucket.tfstate.bucket
}

output "github_deploy_role_arn" {
  description = "IAM Role ARN assumed by GitHub Actions via OIDC (set as secret AWS_DEPLOY_ROLE_ARN)."
  value       = aws_iam_role.github_deploy.arn
}

output "oidc_provider_arn" {
  description = "GitHub OIDC provider ARN in this AWS account."
  value       = local.oidc_provider_arn
}
