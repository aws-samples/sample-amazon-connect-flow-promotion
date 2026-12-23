# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# Customer-managed key for the build logs, the CodeBuild project, the
# artifact store/bucket and the promotions table. Created unless you bring
# your own (kms_key_arn) or opt out (create_kms_key = false -> AWS-managed
# keys and SSE-S3).
locals {
  create_kms_key = var.kms_key_arn == null && var.create_kms_key
  use_kms        = var.kms_key_arn != null || var.create_kms_key
  kms_key_arn    = var.kms_key_arn != null ? var.kms_key_arn : (local.create_kms_key ? aws_kms_key.pipeline[0].arn : null)
}

resource "aws_kms_key" "pipeline" {
  count = local.create_kms_key ? 1 : 0

  description             = "${var.name_prefix} promotion pipelines: build logs, CodeBuild, artifacts and promotions table"
  enable_key_rotation     = true
  deletion_window_in_days = var.kms_deletion_window_days

  # Key policy ("Resource": "*" in a key policy means this key).
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Key administration stays with the account; IAM policies grant use
        # (the build and pipeline roles get kms:Decrypt / kms:GenerateDataKey).
        Sid       = "AccountAdministration"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${local.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        # CloudWatch Logs may use the key only for this stack's build log groups.
        Sid       = "CloudWatchLogsForPromotionBuilds"
        Effect    = "Allow"
        Principal = { Service = "logs.${local.region}.amazonaws.com" }
        Action    = ["kms:Encrypt*", "kms:Decrypt*", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"]
        Resource  = "*"
        Condition = {
          ArnLike = {
            "kms:EncryptionContext:aws:logs:arn" = "arn:${local.partition}:logs:${local.region}:${local.account_id}:log-group:/aws/codebuild/${var.name_prefix}-promote-*"
          }
        }
      },
    ]
  })
}

resource "aws_kms_alias" "pipeline" {
  count = local.create_kms_key ? 1 : 0

  name          = "alias/${var.name_prefix}-promotion-pipeline"
  target_key_id = aws_kms_key.pipeline[0].key_id
}
