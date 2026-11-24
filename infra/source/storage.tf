# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# kics-scan disable=4bc4dd4c-7d8d-405e-a0fb-57fa4c31b4d9
# KICS false positives, verified by hand:
#   S3 Bucket Policy Accepts HTTP Requests - the bucket policy in this file denies every request with aws:SecureTransport = false; KICS cannot follow a count-indexed or dynamic aws_iam_policy_document reference.

# ---------------------------------------------------------------------------
# Export bucket: exporter writes {export_prefix}/..., the importer (this
# account or another) reads it and moves processed objects under
# {archive_root}/. Private, versioned, TLS-only.
# ---------------------------------------------------------------------------
resource "aws_s3_bucket" "exports" {
  #checkov:skip=CKV_AWS_145:SSE-S3 by design - both Lambdas send ServerSideEncryption=AES256; use a CMK for production (SECURITY.md)
  #checkov:skip=CKV_AWS_18:Access logging is a production hardening item (SECURITY.md); not enabled in the sample to keep it self-contained
  #checkov:skip=CKV_AWS_144:Cross-region replication is out of scope for the sample; templates are also kept in Git
  #checkov:skip=CKV2_AWS_62:Event notifications are owned by a single consumer when needed (import trigger); not required otherwise
  bucket        = local.export_bucket_name
  force_destroy = var.force_destroy_buckets
}

resource "aws_s3_bucket_ownership_controls" "exports" {
  bucket = aws_s3_bucket.exports.id
  rule {
    object_ownership = "BucketOwnerEnforced" # ACLs disabled
  }
}

resource "aws_s3_bucket_public_access_block" "exports" {
  bucket                  = aws_s3_bucket.exports.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "exports" {
  bucket = aws_s3_bucket.exports.id
  versioning_configuration {
    status = "Enabled"
  }
}

# SSE-S3: both Lambdas send ServerSideEncryption=AES256 on every write.
resource "aws_s3_bucket_server_side_encryption_configuration" "exports" {
  bucket = aws_s3_bucket.exports.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "exports" {
  bucket = aws_s3_bucket.exports.id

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

  depends_on = [aws_s3_bucket_versioning.exports]
}

data "aws_iam_policy_document" "exports_bucket" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.exports.arn,
      "${aws_s3_bucket.exports.arn}/*",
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

  # Cross-account destination: allow ONLY the importer role of each listed
  # account. The principal is the account root narrowed by an ARN pattern, so
  # the role need not exist yet (the destination stack may be applied later)
  # and no other principal in that account gains access. The importer's own
  # IAM policy must also allow the same actions (the destination stack does).
  dynamic "statement" {
    for_each = local.cross_account_ids
    content {
      sid       = "ImporterList${statement.value}"
      actions   = ["s3:ListBucket"]
      resources = [aws_s3_bucket.exports.arn]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value}:root"]
      }
      condition {
        test     = "ArnLike"
        variable = "aws:PrincipalArn"
        values   = ["arn:${local.partition}:iam::${statement.value}:role/${local.destination_name_prefix}-*-flow-importer-role"]
      }
    }
  }

  dynamic "statement" {
    for_each = local.cross_account_ids
    content {
      sid = "ImporterObjects${statement.value}"
      actions = [
        "s3:GetObject",
        "s3:GetObjectTagging",
        "s3:PutObject",
        "s3:PutObjectTagging",
        "s3:DeleteObject",
      ]
      resources = [
        "${aws_s3_bucket.exports.arn}/${var.export_prefix}/*",
        "${aws_s3_bucket.exports.arn}/${var.archive_root}/*",
        "${aws_s3_bucket.exports.arn}/${local.mapping_s3_prefix}/*",
      ]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value}:root"]
      }
      condition {
        test     = "ArnLike"
        variable = "aws:PrincipalArn"
        values   = ["arn:${local.partition}:iam::${statement.value}:role/${local.destination_name_prefix}-*-flow-importer-role"]
      }
    }
  }
}

resource "aws_s3_bucket_policy" "exports" {
  bucket     = aws_s3_bucket.exports.id
  policy     = data.aws_iam_policy_document.exports_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.exports]
}
