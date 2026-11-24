# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# kics-scan disable=ba2ed23b-52d3-45ca-be25-f6c358d45abd
# KICS false positives, verified by hand:
#   IAM policy allows for data exfiltration - every s3:GetObject statement in this file is scoped to named bucket ARNs/prefixes, never "*"; KICS cannot resolve the interpolated ARNs.

# ---------------------------------------------------------------------------
# Least-privilege importer policy. Connect permissions are scoped to the ONE
# target instance, so an importer bug can never touch the source environment.
# Export-bucket access is granted here AND (across accounts) by the source
# stack's bucket policy - both sides must allow it.
# ---------------------------------------------------------------------------
locals {
  importer_connect_actions = [
    "connect:CreateContactFlow",
    "connect:UpdateContactFlowContent",
    "connect:UpdateContactFlowMetadata",
    "connect:DescribeContactFlow",
    "connect:ListContactFlows",
    "connect:CreateContactFlowModule",
    "connect:UpdateContactFlowModuleContent",
    "connect:UpdateContactFlowModuleMetadata",
    "connect:DescribeContactFlowModule",
    "connect:ListContactFlowModules",
    "connect:CreateView",
    "connect:UpdateViewContent",
    "connect:DescribeView",
    "connect:ListViews",
    "connect:ListQueues",
    "connect:ListPrompts",
    "connect:ListHoursOfOperations",
    "connect:ListRoutingProfiles",
    "connect:ListQuickConnects",
    "connect:ListPhoneNumbersV2",
    "connect:ListLambdaFunctions",
    "connect:ListDataTables",
    "connect:ListDataTableValues",
    # Optional resource loaders (without them those
    # references become reported dummies) and the account-ID lookup.
    "connect:DescribeInstance",
    "connect:ListBots",
    "connect:ListAgentStatuses",
    "connect:ListTaskTemplates",
    "connect:ListUsers",
    "connect:ListSecurityProfiles",
    "connect:ListEvaluationForms",
    "connect:ListIntegrationAssociations",
  ]

  importer_mapping_write_actions = var.mapping_storage == "connect_data_table" ? [
    "connect:BatchCreateDataTableValue",
    "connect:BatchUpdateDataTableValue",
  ] : []

  phone_numbers_arn = "arn:${local.partition}:connect:${local.region}:${local.account_id}:phone-number/*"
  ssm_mapping_arns = [
    "arn:${local.partition}:ssm:${local.region}:${local.account_id}:parameter/connect-flow-promotion/${var.target_env}/flow-mappings",
    "arn:${local.partition}:ssm:${local.region}:${local.account_id}:parameter/connect-flow-promotion/${var.target_env}/flow-mappings/*",
  ]
}

data "aws_iam_policy_document" "importer" {
  statement {
    sid       = "ManageTargetConnectInstance"
    actions   = concat(local.importer_connect_actions, local.importer_mapping_write_actions)
    resources = [local.target_instance_arn, "${local.target_instance_arn}/*", local.phone_numbers_arn]
  }

  statement {
    sid       = "ListExportBucket"
    actions   = ["s3:ListBucket"]
    resources = [local.export_bucket_arn]
  }

  # Read exports, archive them (copy + delete), write diagnostics / mappings.
  statement {
    sid = "ReadArchiveExports"
    actions = [
      "s3:GetObject",
      "s3:GetObjectTagging",
      "s3:PutObject",
      "s3:PutObjectTagging",
      "s3:DeleteObject",
    ]
    resources = [
      "${local.export_bucket_arn}/${var.export_prefix}/*",
      "${local.export_bucket_arn}/${var.archive_root}/*",
      "${local.export_bucket_arn}/${local.mapping_s3_key}",
    ]
  }

  statement {
    sid       = "PublishImportNotifications"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.import_notifications.arn]
  }

  dynamic "statement" {
    for_each = var.mapping_storage == "parameter_store" ? [1] : []
    content {
      sid       = "MappingParameterStore"
      actions   = ["ssm:GetParameter", "ssm:GetParametersByPath", "ssm:PutParameter"]
      resources = local.ssm_mapping_arns
    }
  }

  dynamic "statement" {
    for_each = var.mapping_storage == "dynamodb" ? [1] : []
    content {
      sid       = "MappingDynamoDb"
      actions   = ["dynamodb:Query", "dynamodb:PutItem"]
      resources = [aws_dynamodb_table.mappings[0].arn]
    }
  }
}
