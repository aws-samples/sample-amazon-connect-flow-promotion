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

  # Destination importers may never change what any environment imports:
  # no writes or deletes under the export prefix or the archive root, whatever
  # their own IAM policy says (an explicit deny also covers same-account roles,
  # which an allow-only bucket policy cannot restrict).
  dynamic "statement" {
    for_each = length(local.destination_importers) > 0 ? [1] : []
    content {
      sid    = "DenyImporterWrites"
      effect = "Deny"
      actions = [
        "s3:PutObject",
        "s3:PutObjectTagging",
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
        "s3:DeleteObjectTagging",
      ]
      resources = [
        "${aws_s3_bucket.exports.arn}/${var.export_prefix}/*",
        "${aws_s3_bucket.exports.arn}/${var.archive_root}/*",
      ]
      principals {
        type        = "*"
        identifiers = ["*"]
      }
      condition {
        test     = "ArnEquals"
        variable = "aws:PrincipalArn"
        values   = sort([for d in values(local.destination_importers) : d.role_arn])
      }
    }
  }

  # Cross-account destination environment: allow ONLY its importer role. The
  # principal is the account root narrowed to the exact role ARN, so the role
  # need not exist yet (the destination stack may be applied later) and no
  # other principal in that account gains access. The importer's own IAM
  # policy must also allow the same actions (the destination stack does).
  # ListBucket has no s3:prefix condition on purpose: S3 answers a GetObject
  # for a missing key with 404 only to callers that may list the bucket, and
  # the mapping store reads "no document yet" from that 404 (a 403 fails the
  # import). Listing reveals key names only, never content.
  dynamic "statement" {
    for_each = local.cross_account_importers
    content {
      sid       = "ImporterList${statement.value.sid}"
      actions   = ["s3:ListBucket"]
      resources = [aws_s3_bucket.exports.arn]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value.account_id}:root"]
      }
      condition {
        test     = "StringEquals"
        variable = "aws:PrincipalArn"
        values   = [statement.value.role_arn]
      }
    }
  }

  dynamic "statement" {
    for_each = local.cross_account_importers
    content {
      sid       = "ImporterReadExports${statement.value.sid}"
      actions   = ["s3:GetObject", "s3:GetObjectTagging"]
      resources = ["${aws_s3_bucket.exports.arn}/${var.export_prefix}/*"]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value.account_id}:root"]
      }
      condition {
        test     = "StringEquals"
        variable = "aws:PrincipalArn"
        values   = [statement.value.role_arn]
      }
    }
  }

  # The importer's S3 mapping store (MAPPING_STORAGE = s3) for its own
  # environment only: one document, read-modify-write.
  dynamic "statement" {
    for_each = local.cross_account_importers
    content {
      sid       = "ImporterMapping${statement.value.sid}"
      actions   = ["s3:GetObject", "s3:PutObject"]
      resources = ["${aws_s3_bucket.exports.arn}/${statement.value.mapping_key}"]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value.account_id}:root"]
      }
      condition {
        test     = "StringEquals"
        variable = "aws:PrincipalArn"
        values   = [statement.value.role_arn]
      }
    }
  }

  # Deprecated destination_account_ids: read-only, any importer role of the
  # account that matches the name pattern.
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
      sid       = "ImporterReadExports${statement.value}"
      actions   = ["s3:GetObject", "s3:GetObjectTagging"]
      resources = ["${aws_s3_bucket.exports.arn}/${var.export_prefix}/*"]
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

check "deprecated_destination_account_ids" {
  assert {
    condition     = length(var.destination_account_ids) == 0
    error_message = "destination_account_ids is deprecated and grants read-only access to any '<prefix>-*-flow-importer-role'; list each environment in destination_environments instead (exact role, own mapping document)."
  }
}

resource "aws_s3_bucket_policy" "exports" {
  bucket     = aws_s3_bucket.exports.id
  policy     = data.aws_iam_policy_document.exports_bucket.json
  depends_on = [aws_s3_bucket_public_access_block.exports]
}
