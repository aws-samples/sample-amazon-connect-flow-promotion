# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# kics-scan disable=4bc4dd4c-7d8d-405e-a0fb-57fa4c31b4d9,568a4d22-3517-44a6-a7ad-6a7eed88722c
# KICS false positives, verified by hand:
#   S3 Bucket Policy Accepts HTTP Requests - the bucket policy in this file denies every request with aws:SecureTransport = false; KICS cannot follow a count-indexed or dynamic aws_iam_policy_document reference.
#   S3 Bucket Without Versioning - aws_s3_bucket_versioning (status Enabled) is defined for the bucket in this file; KICS cannot link a count-indexed bucket reference.

# ---------------------------------------------------------------------------
# Exporter trigger: CloudTrail "AWS API Call" events for the SOURCE instance.
# Filtering on the instance is what prevents a loop: the importer's own
# Create*/Update* calls on the TARGET instance must never re-trigger an export.
# ---------------------------------------------------------------------------
locals {
  source_instance_match = [local.source_instance_id, { wildcard = "*instance/${local.source_instance_id}" }]
}

resource "aws_cloudwatch_event_rule" "connect_changes" {
  count       = var.enable_export_event_rule ? 1 : 0
  name        = "${var.name_prefix}-${var.source_env}-connect-changes"
  description = "Connect flow/module/view changes on the ${var.source_env} instance -> exporter."

  event_pattern = jsonencode({
    source        = ["aws.connect"]
    "detail-type" = ["AWS API Call via CloudTrail"]
    detail = {
      eventName = [
        "UpdateContactFlowContent", "CreateContactFlow", "PublishFlowVersion",
        "UpdateContactFlowModuleContent", "CreateContactFlowModule",
        "UpdateViewContent", "CreateView",
      ]
      # Rejected calls are recorded too; they change nothing, so never invoke for them.
      errorCode = [{ exists = false }]
      "$or" = [
        { requestParameters = { instanceId = local.source_instance_match } },
        { requestParameters = { InstanceId = local.source_instance_match } },
      ]
    }
  })
}

resource "aws_cloudwatch_event_target" "exporter" {
  count = var.enable_export_event_rule ? 1 : 0
  rule  = aws_cloudwatch_event_rule.connect_changes[0].name
  arn   = module.exporter.function_arn

  retry_policy {
    maximum_retry_attempts       = 4
    maximum_event_age_in_seconds = 3600
  }

  dead_letter_config {
    arn = module.exporter.dlq_arn
  }
}

resource "aws_lambda_permission" "exporter_from_eventbridge" {
  count         = var.enable_export_event_rule ? 1 : 0
  statement_id  = "AllowConnectChangeRule"
  action        = "lambda:InvokeFunction"
  function_name = module.exporter.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.connect_changes[0].arn
}

# ---------------------------------------------------------------------------
# Reconciliation: a scheduled bulk export of every resource type. Change
# events can be lost (no trail, a CloudTrail delivery gap, an event that
# exhausted its retries); this run re-exports the instance's current state so
# S3, Git and manifest.json converge anyway. Modules and views go first so
# flows that reference them resolve.
# ---------------------------------------------------------------------------
locals {
  reconcile_enabled = var.reconcile_schedule_expression != null
  reconcile_payload = {
    action         = "bulk_export"
    resource_types = ["contact_flow_module", "view", "contact_flow"]
  }
}

resource "aws_cloudwatch_event_rule" "reconcile" {
  count               = local.reconcile_enabled ? 1 : 0
  name                = "${var.name_prefix}-${var.source_env}-reconcile"
  description         = "Scheduled reconciliation bulk export of the ${var.source_env} instance."
  schedule_expression = var.reconcile_schedule_expression
}

resource "aws_cloudwatch_event_target" "reconcile" {
  count = local.reconcile_enabled ? 1 : 0
  rule  = aws_cloudwatch_event_rule.reconcile[0].name
  arn   = module.exporter.function_arn
  input = jsonencode(local.reconcile_payload)

  retry_policy {
    maximum_retry_attempts       = 4
    maximum_event_age_in_seconds = 3600
  }

  dead_letter_config {
    arn = module.exporter.dlq_arn
  }
}

resource "aws_lambda_permission" "exporter_from_reconcile" {
  count         = local.reconcile_enabled ? 1 : 0
  statement_id  = "AllowReconcileSchedule"
  action        = "lambda:InvokeFunction"
  function_name = module.exporter.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.reconcile[0].arn
}

# ---------------------------------------------------------------------------
# Optional management-events trail (only if the account has none).
# ---------------------------------------------------------------------------
resource "aws_s3_bucket" "trail" {
  #checkov:skip=CKV_AWS_145:SSE-S3 by design - both Lambdas send ServerSideEncryption=AES256; use a CMK for production (SECURITY.md)
  #checkov:skip=CKV_AWS_18:Access logging is a production hardening item (SECURITY.md); not enabled in the sample to keep it self-contained
  #checkov:skip=CKV_AWS_144:Cross-region replication is out of scope for the sample; templates are also kept in Git
  #checkov:skip=CKV2_AWS_62:Event notifications are owned by a single consumer when needed (import trigger); not required otherwise
  count         = var.create_cloudtrail ? 1 : 0
  bucket        = "${var.name_prefix}-trail-${local.account_id}-${local.region}"
  force_destroy = var.force_destroy_buckets
}

# CloudTrail still sends x-amz-acl=bucket-owner-full-control (required by the
# bucket policy below); S3 accepts that canned ACL with ACLs disabled.
resource "aws_s3_bucket_ownership_controls" "trail" {
  count  = var.create_cloudtrail ? 1 : 0
  bucket = aws_s3_bucket.trail[0].id
  rule {
    object_ownership = "BucketOwnerEnforced" # ACLs disabled
  }
}

resource "aws_s3_bucket_public_access_block" "trail" {
  count                   = var.create_cloudtrail ? 1 : 0
  bucket                  = aws_s3_bucket.trail[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "trail" {
  count  = var.create_cloudtrail ? 1 : 0
  bucket = aws_s3_bucket.trail[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "trail" {
  count  = var.create_cloudtrail ? 1 : 0
  bucket = aws_s3_bucket.trail[0].id

  rule {
    id     = "expire-noncurrent-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.trail]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "trail" {
  count  = var.create_cloudtrail ? 1 : 0
  bucket = aws_s3_bucket.trail[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

locals {
  trail_name = "${var.name_prefix}-management-events"
  trail_arn  = "arn:${local.partition}:cloudtrail:${local.region}:${local.account_id}:trail/${local.trail_name}"
}

data "aws_iam_policy_document" "trail_bucket" {
  count = var.create_cloudtrail ? 1 : 0

  statement {
    sid       = "CloudTrailAclCheck"
    actions   = ["s3:GetBucketAcl"]
    resources = [aws_s3_bucket.trail[0].arn]
    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.trail_arn]
    }
  }

  statement {
    sid       = "CloudTrailWrite"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.trail[0].arn}/AWSLogs/${local.account_id}/*"]
    principals {
      type        = "Service"
      identifiers = ["cloudtrail.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.trail_arn]
    }
    condition {
      test     = "StringEquals"
      variable = "s3:x-amz-acl"
      values   = ["bucket-owner-full-control"]
    }
  }

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.trail[0].arn,
      "${aws_s3_bucket.trail[0].arn}/*",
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

resource "aws_s3_bucket_policy" "trail" {
  count      = var.create_cloudtrail ? 1 : 0
  bucket     = aws_s3_bucket.trail[0].id
  policy     = data.aws_iam_policy_document.trail_bucket[0].json
  depends_on = [aws_s3_bucket_public_access_block.trail]
}

resource "aws_cloudtrail" "management" {
  #checkov:skip=CKV2_AWS_10:Optional trail exists only to feed EventBridge; send it to CloudWatch Logs in production if you need log search
  count                         = var.create_cloudtrail ? 1 : 0
  name                          = local.trail_name
  s3_bucket_name                = aws_s3_bucket.trail[0].id
  include_global_service_events = true
  is_multi_region_trail         = false
  enable_log_file_validation    = true
  kms_key_id                    = var.kms_key_arn

  depends_on = [aws_s3_bucket_policy.trail]
}
