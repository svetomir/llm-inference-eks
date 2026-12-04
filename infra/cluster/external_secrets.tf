# AWS side of External Secrets Operator: a role for its service account, through EKS Pod
# Identity, that can read only the Secrets Manager secrets the cluster needs. ESO itself
# and its ClusterSecretStore come from scripts/bootstrap.sh and platform/secrets/.

data "aws_secretsmanager_secret" "argocd_github_app" {
  name = var.argocd_github_app_secret_name
}

data "aws_secretsmanager_secret" "vllm_api_key" {
  name = var.vllm_api_key_secret_name
}

# Trust policy for every Pod Identity role in this stack.
data "aws_iam_policy_document" "pod_identity_assume" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "external_secrets" {
  name               = "${var.cluster_name}-external-secrets"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
}

# One statement per secret ESO may read. Not the Tailscale secret: only the router reads it.
data "aws_iam_policy_document" "external_secrets" {
  statement {
    sid       = "ArgoCDGitHubApp"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [data.aws_secretsmanager_secret.argocd_github_app.arn]
  }

  statement {
    sid       = "VLLMAPIKey"
    actions   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    resources = [data.aws_secretsmanager_secret.vllm_api_key.arn]
  }
}

resource "aws_iam_role_policy" "external_secrets" {
  name   = "read-secrets"
  role   = aws_iam_role.external_secrets.id
  policy = data.aws_iam_policy_document.external_secrets.json
}

resource "aws_eks_pod_identity_association" "external_secrets" {
  cluster_name    = module.eks.cluster_name
  namespace       = "external-secrets"
  service_account = "external-secrets"
  role_arn        = aws_iam_role.external_secrets.arn
}
