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

  # Versions: a snapshot before an existing resource is overwritten
  # (CREATE_VERSION_BEFORE_UPDATE) and the version a release alias points at.
  # Releases cover flows and modules only, so views need theirs only for the snapshot.
  importer_version_actions = concat(
    var.create_version_before_update || local.release_alias_enabled ? [
      "connect:CreateContactFlowVersion",
      "connect:CreateContactFlowModuleVersion",
    ] : [],
    var.create_version_before_update ? ["connect:CreateViewVersion"] : [],
  )

  # Release alias (RELEASE_ALIAS_NAME): find the alias, create it or move it,
  # and move it back if a later resource of the same release fails. No delete.
  importer_alias_actions = local.release_alias_enabled ? [
    "connect:ListContactFlowAliases",
    "connect:DescribeContactFlowAlias",
    "connect:CreateContactFlowAlias",
    "connect:UpdateContactFlowAlias",
    "connect:ListContactFlowModuleAliases",
    "connect:DescribeContactFlowModuleAlias",
    "connect:CreateContactFlowModuleAlias",
    "connect:UpdateContactFlowModuleAlias",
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
    actions   = concat(local.importer_connect_actions, local.importer_mapping_write_actions, local.importer_version_actions, local.importer_alias_actions)
    resources = [local.target_instance_arn, "${local.target_instance_arn}/*", local.phone_numbers_arn]
  }

  statement {
    sid       = "ListExportBucket"
    actions   = ["s3:ListBucket"]
    resources = [local.export_bucket_arn]
  }

  # Templates: exports and the pipeline's plan deliveries.
  statement {
    sid     = "ReadTemplates"
    actions = ["s3:GetObject", "s3:GetObjectTagging"]
    resources = [
      "${local.export_bucket_arn}/${var.export_prefix}/*",
      "${local.export_bucket_arn}/${local.plan_prefix}/*",
    ]
  }

  # Archiving (copy under archive_root, then delete the imported object and
  # its older versions) only when ARCHIVE_AFTER_IMPORT is on. CopyObject
  # copies the source tag-set by default, hence PutObjectTagging.
  dynamic "statement" {
    for_each = local.archive_after_import ? [1] : []
    content {
      sid       = "ArchiveImportedTemplates"
      actions   = ["s3:PutObject", "s3:PutObjectTagging"]
      resources = ["${local.export_bucket_arn}/${var.archive_root}/*"]
    }
  }

  dynamic "statement" {
    for_each = local.archive_after_import ? [1] : []
    content {
      sid       = "RemoveImportedTemplates"
      actions   = ["s3:DeleteObject"]
      resources = ["${local.export_bucket_arn}/${var.export_prefix}/*"]
    }
  }

  # Rejected module content (DUMP_INVALID_MODULE_CONTENT), this environment's folder only.
  dynamic "statement" {
    for_each = var.dump_invalid_module_content ? [1] : []
    content {
      sid       = "WriteInvalidModuleDiagnostics"
      actions   = ["s3:PutObject"]
      resources = ["${local.export_bucket_arn}/${var.archive_root}/invalid-modules/${var.target_env}/*"]
    }
  }

  # S3 mapping store: one document per target environment, read-modify-write.
  dynamic "statement" {
    for_each = var.mapping_storage == "s3" ? [1] : []
    content {
      sid       = "MappingS3"
      actions   = ["s3:GetObject", "s3:PutObject"]
      resources = ["${local.export_bucket_arn}/${local.mapping_s3_key}"]
    }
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
