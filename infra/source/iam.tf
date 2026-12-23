# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Least-privilege exporter policy. Connect permissions are scoped to the ONE
# source instance, so an exporter bug can never change a flow.
# ---------------------------------------------------------------------------
locals {
  exporter_connect_read_actions = [
    "connect:DescribeContactFlow",
    "connect:ListContactFlows",
    "connect:DescribeContactFlowModule",
    "connect:ListContactFlowModules",
    "connect:DescribeView",
    "connect:ListViews",
    "connect:ListQueues",
    "connect:ListRoutingProfiles",
    "connect:ListPrompts",
    "connect:ListHoursOfOperations",
    "connect:ListQuickConnects",
    "connect:ListUsers",
    "connect:ListSecurityProfiles",
    "connect:ListAgentStatuses",
    "connect:ListPhoneNumbersV2",
    "connect:ListTaskTemplates",
    "connect:ListLambdaFunctions",
    "connect:ListDataTables",
    # Without these, evaluation form / integration
    # association UUIDs are unresolvable and strict mode fails the export.
    "connect:ListEvaluationForms",
    "connect:ListIntegrationAssociations",
  ]

  phone_numbers_arn = "arn:${local.partition}:connect:${local.region}:${local.account_id}:phone-number/*"

  exporter_function_name = "${var.name_prefix}-${var.source_env}-flow-exporter"
  # Built from the name: module.exporter.function_arn here would make the
  # function's own policy depend on the function (a dependency cycle).
  exporter_function_arn = "arn:${local.partition}:lambda:${local.region}:${local.account_id}:function:${local.exporter_function_name}"
}

data "aws_iam_policy_document" "exporter" {
  statement {
    sid       = "ReadSourceConnectInstance"
    actions   = local.exporter_connect_read_actions
    resources = [local.source_instance_arn, "${local.source_instance_arn}/*", local.phone_numbers_arn]
  }

  statement {
    sid       = "WriteExports"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.exports.arn}/${var.export_prefix}/*"]
  }

  # Superseded-export archiving: list the resource's older exports, then copy
  # each under <archive_root>/superseded/ and delete it. CopyObject copies the
  # source tag-set by default, hence the two tagging actions.
  dynamic "statement" {
    for_each = var.archive_superseded_exports ? [1] : []
    content {
      sid       = "ListExports"
      actions   = ["s3:ListBucket"]
      resources = [aws_s3_bucket.exports.arn]
      condition {
        test     = "StringLike"
        variable = "s3:prefix"
        values   = ["${var.export_prefix}/*"]
      }
    }
  }

  dynamic "statement" {
    for_each = var.archive_superseded_exports ? [1] : []
    content {
      sid       = "MoveSupersededExports"
      actions   = ["s3:GetObject", "s3:GetObjectTagging", "s3:DeleteObject"]
      resources = ["${aws_s3_bucket.exports.arn}/${var.export_prefix}/*"]
    }
  }

  dynamic "statement" {
    for_each = var.archive_superseded_exports ? [1] : []
    content {
      sid       = "ArchiveSupersededExports"
      actions   = ["s3:PutObject", "s3:PutObjectTagging"]
      resources = ["${aws_s3_bucket.exports.arn}/${var.archive_root}/superseded/*"]
    }
  }

  # A bulk export close to its deadline hands the rest to a fresh async invocation of itself.
  dynamic "statement" {
    for_each = var.bulk_export_continuation ? [1] : []
    content {
      sid       = "ContinueBulkExport"
      actions   = ["lambda:InvokeFunction"]
      resources = [local.exporter_function_arn]
    }
  }

  # Commit exports to the CodeCommit repository (and prune deleted resources / write manifest.json).
  dynamic "statement" {
    for_each = var.enable_codecommit ? [1] : []
    content {
      sid = "CommitToRepository"
      actions = [
        "codecommit:GetBranch",
        "codecommit:GetFile",
        "codecommit:GetFolder",
        "codecommit:PutFile",
        "codecommit:CreateCommit",
        "codecommit:GetRepository",
      ]
      resources = [local.repo_arn]
    }
  }

  dynamic "statement" {
    for_each = var.bitbucket.enabled ? [1] : []
    content {
      sid       = "ReadBitbucketCredentials"
      actions   = ["secretsmanager:GetSecretValue"]
      resources = [local.bitbucket_secret_arn]
    }
  }
}
