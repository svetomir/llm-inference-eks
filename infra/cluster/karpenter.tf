# The AWS side of Karpenter:
# - the controller role, bound to kube-system/karpenter through EKS Pod Identity
# - the role its nodes run as, with an access entry so they can join the cluster
# - the SQS queue and EventBridge rules that deliver spot interruption warnings
# The controller and its NodePools are deployed from platform/ by ArgoCD.
module "karpenter" {
  # v21.30.2, pinned to its commit (see "Module pins" in README.md).
  source = "git::https://github.com/terraform-aws-modules/terraform-aws-eks.git//modules/karpenter?ref=25c846a384bc66d16cc801d2f851431deb38de5d"

  cluster_name = module.eks.cluster_name

  # Fixed names: the EC2NodeClass and the Helm values in platform/ refer to them.
  iam_role_name                 = "${var.cluster_name}-karpenter"
  iam_role_use_name_prefix      = false
  node_iam_role_name            = "${var.cluster_name}-karpenter-node"
  node_iam_role_use_name_prefix = false
  queue_name                    = "${var.cluster_name}-karpenter"

  node_iam_role_additional_policies = {
    # Shell access to nodes through SSM Session Manager instead of SSH keys.
    AmazonSSMManagedInstanceCore = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  }
}
