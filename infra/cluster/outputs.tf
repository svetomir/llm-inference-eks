output "cluster_name" {
  description = "EKS cluster name."
  value       = module.eks.cluster_name
}

output "tailscale_router_instance_id" {
  description = "Tailscale subnet router. For a break-glass shell: aws ssm start-session --target <id>."
  value       = aws_instance.router.id
}

output "karpenter_node_role_name" {
  description = "IAM role for Karpenter nodes. The EC2NodeClass in platform/ refers to it."
  value       = module.karpenter.node_iam_role_name
}

output "karpenter_queue_name" {
  description = "SQS queue for interruption events: Karpenter's settings.interruptionQueue."
  value       = module.karpenter.queue_name
}
