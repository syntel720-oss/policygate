output "alb_dns_name" {
  description = "Public DNS name of the PolicyGate Application Load Balancer."
  value       = aws_lb.main.dns_name
}

output "alb_url" {
  description = "Base HTTP URL of the deployed PolicyGate gateway."
  value       = "http://${aws_lb.main.dns_name}"
}

output "ecr_repo_url" {
  description = "ECR repository URL for PolicyGate container images."
  value       = aws_ecr_repository.app.repository_url
}

output "audit_bucket_name" {
  description = "Encrypted S3 bucket receiving immutable JSON audit logs."
  value       = aws_s3_bucket.audit.bucket
}

output "runtime_secret_arn" {
  description = "Secrets Manager ARN storing generated JWT_SECRET_KEY and PLATFORM_ADMIN_KEY."
  value       = aws_secretsmanager_secret.runtime.arn
}

output "dashboard_url" {
  description = "Direct AWS Console URL for the PolicyGate CloudWatch dashboard."
  value       = "https://${var.region}.console.aws.amazon.com/cloudwatch/home?region=${var.region}#dashboards:name=${aws_cloudwatch_dashboard.main.dashboard_name}"
}
