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
