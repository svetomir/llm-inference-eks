# AWS access for serving/: Pod Identity roles scoped to the models/ prefix of the model
# bucket and to the vLLM image repository (both created by infra/bootstrap).
# - vllm: reads weights when a vLLM pod starts
# - model-sync: writes weights, for the one-off Hugging Face to S3 copy job
# - image-copy: pushes the vLLM image, for the one-off Docker Hub to ECR copy job
# GPU nodes pull the image with their node role (AmazonEC2ContainerRegistryPullOnly,
# attached by the Karpenter module), so vllm needs no ECR access.

data "aws_s3_bucket" "models" {
  bucket = var.models_bucket
}

locals {
  models_prefix_arn = "${data.aws_s3_bucket.models.arn}/models/*"
}

resource "aws_iam_role" "vllm" {
  name               = "${var.cluster_name}-vllm"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
}

data "aws_iam_policy_document" "vllm" {
  statement {
    sid       = "ListModels"
    actions   = ["s3:ListBucket"]
    resources = [data.aws_s3_bucket.models.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["models/*"]
    }
  }

  statement {
    sid       = "ReadModels"
    actions   = ["s3:GetObject"]
    resources = [local.models_prefix_arn]
  }
}

resource "aws_iam_role_policy" "vllm" {
  name   = "read-models"
  role   = aws_iam_role.vllm.id
  policy = data.aws_iam_policy_document.vllm.json
}

resource "aws_eks_pod_identity_association" "vllm" {
  cluster_name    = module.eks.cluster_name
  namespace       = "serving"
  service_account = "vllm"
  role_arn        = aws_iam_role.vllm.arn
}

resource "aws_iam_role" "model_sync" {
  name               = "${var.cluster_name}-model-sync"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
}

data "aws_iam_policy_document" "model_sync" {
  statement {
    sid       = "ListModels"
    actions   = ["s3:ListBucket"]
    resources = [data.aws_s3_bucket.models.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["models/*"]
    }
  }

  statement {
    sid       = "WriteModels"
    actions   = ["s3:GetObject", "s3:PutObject", "s3:AbortMultipartUpload"]
    resources = [local.models_prefix_arn]
  }
}

resource "aws_iam_role_policy" "model_sync" {
  name   = "write-models"
  role   = aws_iam_role.model_sync.id
  policy = data.aws_iam_policy_document.model_sync.json
}

resource "aws_eks_pod_identity_association" "model_sync" {
  cluster_name    = module.eks.cluster_name
  namespace       = "serving"
  service_account = "model-sync"
  role_arn        = aws_iam_role.model_sync.arn
}

data "aws_ecr_repository" "vllm" {
  name = var.vllm_image_repository
}

resource "aws_iam_role" "image_copy" {
  name               = "${var.cluster_name}-image-copy"
  assume_role_policy = data.aws_iam_policy_document.pod_identity_assume.json
}

data "aws_iam_policy_document" "image_copy" {
  # Registry login; ECR doesn't scope this action to a repository.
  statement {
    sid       = "Login"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "PushImage"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = [data.aws_ecr_repository.vllm.arn]
  }
}

resource "aws_iam_role_policy" "image_copy" {
  name   = "push-vllm-image"
  role   = aws_iam_role.image_copy.id
  policy = data.aws_iam_policy_document.image_copy.json
}

resource "aws_eks_pod_identity_association" "image_copy" {
  cluster_name    = module.eks.cluster_name
  namespace       = "serving"
  service_account = "image-copy"
  role_arn        = aws_iam_role.image_copy.arn
}
