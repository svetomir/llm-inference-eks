# Model weights, copied once from Hugging Face by serving/jobs/sync-model.yaml, so each
# cluster session loads them from S3 instead of downloading them again. Kept between
# sessions like the rest of this stack. The weights are public models; the bucket is
# private anyway.
resource "aws_s3_bucket" "models" {
  #checkov:skip=CKV_AWS_18:Access logs would need a second bucket; only two Pod Identity roles touch this one.
  #checkov:skip=CKV_AWS_21:Versioning isn't needed: every object can be downloaded again from Hugging Face.
  #checkov:skip=CKV_AWS_144:Cross-region replication isn't needed for re-downloadable public weights.
  #checkov:skip=CKV_AWS_145:SSE-S3 is enough for public model weights; a KMS key adds cost and nothing else.
  #checkov:skip=CKV2_AWS_62:Nothing consumes bucket event notifications.
  bucket = var.models_bucket
}

resource "aws_s3_bucket_public_access_block" "models" {
  bucket                  = aws_s3_bucket.models.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "models" {
  bucket = aws_s3_bucket.models.id

  # A sync job killed mid-upload leaves multipart parts that are billed until aborted.
  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

data "aws_iam_policy_document" "models_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.models.arn,
      "${aws_s3_bucket.models.arn}/*",
    ]

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "models" {
  bucket = aws_s3_bucket.models.id
  policy = data.aws_iam_policy_document.models_tls_only.json

  depends_on = [aws_s3_bucket_public_access_block.models]
}
