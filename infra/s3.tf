data "aws_caller_identity" "current" {}

# S3 defaults to SSE-S3 encryption and bucket owner enforced ownership.
resource "aws_s3_bucket" "artifacts" {
  bucket = "${local.name}-${data.aws_caller_identity.current.account_id}-${var.region}"

  # Allow tofu destroy to empty this lab bucket.
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "artifacts" {
  bucket = aws_s3_bucket.artifacts.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
