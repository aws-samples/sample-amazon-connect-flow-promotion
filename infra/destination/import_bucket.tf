# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# kics-scan disable=4bc4dd4c-7d8d-405e-a0fb-57fa4c31b4d9,568a4d22-3517-44a6-a7ad-6a7eed88722c
# KICS false positives, verified by hand:
#   S3 Bucket Policy Accepts HTTP Requests - the bucket policy in this file denies every request with aws:SecureTransport = false; KICS cannot follow a count-indexed or dynamic aws_iam_policy_document reference.
#   S3 Bucket Without Versioning - aws_s3_bucket_versioning (status Enabled) is defined for the bucket in this file; KICS cannot link a count-indexed bucket reference.

# ---------------------------------------------------------------------------
# Import bucket (create_import_bucket = true): the landing zone for templates
# a promotion pipeline delivers into THIS account. Layout the importer reads:
#   {export_prefix}/{contact-flows|contact-flow-modules|views}/{source_env}/<Name>_<ts>.json
#   plans/<plan_id>/{export_prefix}/...  (the pipeline's Plan stage; expires after plan_retention_days)
# Processed objects move under {archive_root}/. Private, versioned, TLS-only.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket" "imports" {
  #checkov:skip=CKV_AWS_145:SSE-S3 by design - both Lambdas send ServerSideEncryption=AES256; use a CMK for production (SECURITY.md)
  #checkov:skip=CKV_AWS_18:Access logging is a production hardening item (SECURITY.md); not enabled in the sample to keep it self-contained
  #checkov:skip=CKV_AWS_144:Cross-region replication is out of scope for the sample; templates are also kept in Git
  #checkov:skip=CKV2_AWS_62:Event notifications are owned by a single consumer when needed (import trigger); not required otherwise
  count = var.create_import_bucket ? 1 : 0

  bucket        = local.import_bucket_name
  force_destroy = var.force_destroy_buckets
}

resource "aws_s3_bucket_ownership_controls" "imports" {
  count  = var.create_import_bucket ? 1 : 0
  bucket = aws_s3_bucket.imports[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "imports" {
  count                   = var.create_import_bucket ? 1 : 0
  bucket                  = aws_s3_bucket.imports[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "imports" {
  count  = var.create_import_bucket ? 1 : 0
  bucket = aws_s3_bucket.imports[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

# SSE-S3: the importer sends ServerSideEncryption=AES256 on every write.
resource "aws_s3_bucket_server_side_encryption_configuration" "imports" {
  count  = var.create_import_bucket ? 1 : 0
  bucket = aws_s3_bucket.imports[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "imports" {
  count  = var.create_import_bucket ? 1 : 0
  bucket = aws_s3_bucket.imports[0].id

  rule {
    id     = "expire-noncurrent-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_expiration_days
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  dynamic "rule" {
    for_each = var.archive_expiration_days > 0 ? [1] : []
    content {
      id     = "expire-archive"
      status = "Enabled"
      filter {
        prefix = "${var.archive_root}/"
      }
      expiration {
        days = var.archive_expiration_days
      }
      abort_incomplete_multipart_upload {
        days_after_initiation = 7
      }
    }
  }

  # Plan deliveries are only needed while a pipeline execution waits for approval.
  rule {
    id     = "expire-plans"
    status = "Enabled"
    filter {
      prefix = "${local.plan_prefix}/"
    }
    expiration {
      days = var.plan_retention_days
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.imports]
}

data "aws_iam_policy_document" "imports_bucket" {
  count = var.create_import_bucket ? 1 : 0

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.imports[0].arn,
      "${aws_s3_bucket.imports[0].arn}/*",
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

resource "aws_s3_bucket_policy" "imports" {
  count      = var.create_import_bucket ? 1 : 0
  bucket     = aws_s3_bucket.imports[0].id
  policy     = data.aws_iam_policy_document.imports_bucket[0].json
  depends_on = [aws_s3_bucket_public_access_block.imports]
}
