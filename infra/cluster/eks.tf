# The role people sign in with through IAM Identity Center. Looked up rather than written
# down, so no account ID lands in Git and CI resolves the same ARN as a local plan.
data "aws_iam_roles" "admin" {
  name_regex  = "^AWSReservedSSO_${var.admin_permission_set}_[0-9a-f]+$"
  path_prefix = "/aws-reserved/sso.amazonaws.com/"

  lifecycle {
    postcondition {
      condition     = length(self.arns) == 1
      error_message = "Expected exactly one IAM Identity Center role for the ${var.admin_permission_set} permission set."
    }
  }
}

module "eks" {
  # v21.30.2, pinned to its commit (see "Module pins" in README.md).
  source = "git::https://github.com/terraform-aws-modules/terraform-aws-eks.git?ref=25c846a384bc66d16cc801d2f851431deb38de5d"

  name               = var.cluster_name
  kubernetes_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  # Private API endpoint only. A laptop reaches it over Tailscale through the subnet
  # router (tailscale.tf); requests still need IAM credentials that map to an access entry.
  endpoint_public_access  = false
  endpoint_private_access = true

  # Access entries only, no aws-auth ConfigMap. Admin goes to the Identity Center role by
  # name instead of to "whoever applied": CI plans as a different role, so a creator-based
  # entry would show up as a change on every CI plan.
  authentication_mode = "API"
  access_entries = {
    admin = {
      principal_arn = one(data.aws_iam_roles.admin.arns)
      policy_associations = {
        cluster_admin = {
          policy_arn   = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
          access_scope = { type = "cluster" }
        }
      }
    }
  }

  # Workloads get AWS permissions through EKS Pod Identity, so no IRSA OIDC provider.
  enable_irsa = false

  # EKS 1.28 and later envelope-encrypts all Kubernetes API data with an AWS-owned key by
  # default. A customer-managed key would add cost and a deletion window to every teardown.
  create_kms_key    = false
  encryption_config = null

  cloudwatch_log_group_retention_in_days = 7

  addons = {
    vpc-cni                = { before_compute = true }
    eks-pod-identity-agent = { before_compute = true }
    kube-proxy             = {}
    coredns                = {}
  }

  # Runs CoreDNS, ArgoCD and the Karpenter controller on Graviton (arm64), which is
  # cheaper than x86 at the same size. Every other node, GPU nodes included, comes
  # from Karpenter.
  eks_managed_node_groups = {
    system = {
      ami_type       = "AL2023_ARM_64_STANDARD"
      instance_types = var.system_node_instance_types
      capacity_type  = "ON_DEMAND"
      min_size       = 2
      max_size       = 3
      desired_size   = 2

      labels = {
        pool = "system"
      }
    }
  }

  # Karpenter finds the node security group by this tag.
  node_security_group_tags = {
    "karpenter.sh/discovery" = var.cluster_name
  }
}
