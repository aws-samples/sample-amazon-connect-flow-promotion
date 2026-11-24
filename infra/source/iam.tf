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
