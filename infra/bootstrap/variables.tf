variable "account_id" {
  description = "The only AWS account this stack may touch."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account ID."
  }
}

variable "region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "state_bucket" {
  description = "Existing S3 bucket that holds Terraform state."
  type        = string
}

variable "state_prefix" {
  description = "Key prefix for this project's state files in the bucket."
  type        = string
  default     = "llm-inference-eks"
}

variable "github_repository" {
  description = "GitHub repository allowed to assume the CI role, as owner/name."
  type        = string
  default     = "svetomir/llm-inference-eks"
}

# Repos created after 2026-07-15 get OIDC subjects with immutable numeric IDs, so a recycled
# owner or repo name can't assume the role. Look them up with:
#   gh api repos/OWNER/REPO --jq '"owner_id=\(.owner.id) repo_id=\(.id)"'
variable "github_owner_id" {
  description = "Numeric ID of the GitHub repository owner."
  type        = string
  default     = "6276860"

  validation {
    condition     = can(regex("^[0-9]+$", var.github_owner_id))
    error_message = "github_owner_id must be numeric."
  }
}

variable "github_repository_id" {
  description = "Numeric ID of the GitHub repository."
  type        = string
  default     = "1479436726"

  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_id))
    error_message = "github_repository_id must be numeric."
  }
}

variable "models_bucket" {
  description = "S3 bucket for model weights. Globally unique; the random suffix keeps account IDs and names out of it. infra/cluster and serving/ use the same name."
  type        = string
  default     = "llm-inference-eks-models-x7k2p9"
}

variable "vllm_image_repository" {
  description = "ECR repository for the vLLM image, named after its Docker Hub path. infra/cluster, scripts/bootstrap.sh and serving/jobs/copy-image.yaml use the same name."
  type        = string
  default     = "vllm/vllm-openai"
}

variable "budget_email" {
  description = "Email address that receives budget alerts. Sensitive, so plans posted on pull requests don't show it."
  type        = string
  sensitive   = true

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_email))
    error_message = "budget_email must be an email address."
  }
}

variable "budget_alert_thresholds_usd" {
  description = "Monthly account spend, in USD, at which an alert is sent. The largest is the budget limit."
  type        = list(number)
  default     = [50, 100, 200]
}
