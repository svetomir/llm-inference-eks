# The vLLM image, copied once from Docker Hub by serving/jobs/copy-image.yaml, so GPU
# nodes pull it from ECR in the region instead of from Docker Hub through the NAT gateway
# (183 s of a 7 min 51 s cold start; docs/cold-start.md). Kept between sessions like the
# rest of this stack. Its layers come through the cluster VPC's S3 gateway endpoint.
resource "aws_ecr_repository" "vllm" {
  name = var.vllm_image_repository
  # A tag is pushed once per vLLM version and never moved.
  image_tag_mutability = "IMMUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }

  # The AWS managed key (aws/ecr): no key to pay for or manage, and nodes need no KMS
  # permissions to pull.
  encryption_configuration {
    encryption_type = "KMS"
  }
}

# About 10 GB per vLLM version, at $0.10 per GB-month: keep the latest two.
resource "aws_ecr_lifecycle_policy" "vllm" {
  repository = aws_ecr_repository.vllm.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the two newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 2
      }
      action = { type = "expire" }
    }]
  })
}
