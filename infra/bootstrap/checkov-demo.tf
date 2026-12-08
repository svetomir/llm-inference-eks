# DELIBERATELY INSECURE: a bucket anyone on the internet can read. This file exists only
# on the checkov-demo branch, to show that Checkov in CI and the ruleset on main block a
# public bucket. Never merge it.
#
# The skips below silence the checks that aren't about public access, so the PR fails
# only on what it demonstrates.
resource "aws_s3_bucket" "checkov_demo" {
  #checkov:skip=CKV_AWS_18:Not what this demo tests (access logging).
  #checkov:skip=CKV_AWS_19:Not what this demo tests (encryption).
  #checkov:skip=CKV_AWS_21:Not what this demo tests (versioning).
  #checkov:skip=CKV_AWS_144:Not what this demo tests (replication).
  #checkov:skip=CKV_AWS_145:Not what this demo tests (KMS).
  #checkov:skip=CKV2_AWS_61:Not what this demo tests (lifecycle).
  #checkov:skip=CKV2_AWS_62:Not what this demo tests (event notifications).
  bucket = "llm-inference-eks-checkov-demo"
}

# Every protection against public access turned off.
resource "aws_s3_bucket_public_access_block" "checkov_demo" {
  bucket                  = aws_s3_bucket.checkov_demo.id
  block_public_acls       = false
  block_public_policy     = false
  ignore_public_acls      = false
  restrict_public_buckets = false
}

# Anyone may read every object.
resource "aws_s3_bucket_policy" "checkov_demo" {
  bucket = aws_s3_bucket.checkov_demo.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "PublicRead"
      Effect    = "Allow"
      Principal = "*"
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.checkov_demo.arn}/*"
    }]
  })
}
