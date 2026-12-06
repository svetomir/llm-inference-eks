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

variable "availability_zone_ids" {
  description = "Zone IDs for the VPC's subnets. IDs rather than names, because names map to different physical zones in each account. Each zone must offer g6 and t4g instances."
  type        = list(string)
  default     = ["use1-az1", "use1-az2", "use1-az4"]

  validation {
    condition     = length(var.availability_zone_ids) >= 2 && length(var.availability_zone_ids) <= 3
    error_message = "Use two or three zones: EKS needs at least two, and the subnet layout fits three."
  }

  validation {
    condition     = !contains(var.availability_zone_ids, "use1-az3")
    error_message = "EKS can't place a control plane in use1-az3."
  }
}

variable "cluster_name" {
  description = "EKS cluster name. Also names the VPC and Karpenter's IAM roles and queue, which platform/ refers to."
  type        = string
  default     = "llm-inference"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes version. 1.37 needs Karpenter 1.15 or later."
  type        = string
  default     = "1.37"
}

variable "admin_permission_set" {
  description = "IAM Identity Center permission set whose role gets cluster admin."
  type        = string
  default     = "AdministratorAccess"
}

variable "tailscale_secret_name" {
  description = "Secrets Manager secret, created by infra/bootstrap, that holds the Tailscale OAuth client secret."
  type        = string
  default     = "llm-inference/tailscale-oauth"
}

variable "argocd_github_app_secret_name" {
  description = "Secrets Manager secret, created by infra/bootstrap, that holds the GitHub App Argo CD reads the repo with. External Secrets Operator may read it."
  type        = string
  default     = "llm-inference/argocd-github-app"
}

variable "vllm_api_key_secret_name" {
  description = "Secrets Manager secret, created by infra/bootstrap, that holds vLLM's API key. External Secrets Operator may read it."
  type        = string
  default     = "llm-inference/vllm-api-key"
}

variable "models_bucket" {
  description = "S3 bucket for model weights, created by infra/bootstrap. Must match its models_bucket."
  type        = string
  default     = "llm-inference-eks-models-x7k2p9"
}

variable "vllm_image_repository" {
  description = "ECR repository for the vLLM image, created by infra/bootstrap. Must match its vllm_image_repository."
  type        = string
  default     = "vllm/vllm-openai"
}

variable "tailscale_tag" {
  description = "Tag the subnet router joins the tailnet with. The OAuth client must be allowed to use it, and the tailnet policy auto-approves its routes."
  type        = string
  default     = "tag:llm-inference-router"

  validation {
    condition     = startswith(var.tailscale_tag, "tag:")
    error_message = "tailscale_tag must start with \"tag:\"."
  }
}

variable "system_node_instance_types" {
  description = "Instance types for the on-demand node group that runs CoreDNS, ArgoCD and Karpenter. Must be arm64 (Graviton) to match the node group's AMI."
  type        = list(string)
  default     = ["t4g.large"]
}
