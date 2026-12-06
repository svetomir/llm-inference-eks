output "ci_plan_role_arn" {
  description = "Role GitHub Actions assumes for terraform plan. Store it as the repo variable AWS_PLAN_ROLE_ARN."
  value       = aws_iam_role.ci_plan.arn
}

output "models_bucket" {
  description = "S3 bucket that holds model weights."
  value       = aws_s3_bucket.models.id
}

output "vllm_image_repository_url" {
  description = "ECR repository for the vLLM image. Contains the account ID: don't copy it into Git."
  value       = aws_ecr_repository.vllm.repository_url
}

output "github_oidc_provider_arn" {
  description = "IAM OIDC provider for GitHub Actions."
  value       = aws_iam_openid_connect_provider.github.arn
}
