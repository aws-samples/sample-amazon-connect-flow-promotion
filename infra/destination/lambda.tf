# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Environment variables read by the Lambda. Empty optional values are dropped rather than set to "".
# AWS_REGION is not set: Lambda provides it and reserves the name.
# ---------------------------------------------------------------------------
locals {
  proxy_env = var.https_proxy != "" ? {
    HTTPS_PROXY = var.https_proxy
    HTTP_PROXY  = var.https_proxy
  } : {}

  importer_env_all = merge(
    {
      TARGET_INSTANCE_ID            = local.target_instance_id
      TARGET_ENV                    = var.target_env
      SOURCE_ENV                    = var.source_env
      S3_BUCKET                     = local.export_bucket_name
      MAPPING_STORAGE               = var.mapping_storage
      CONNECT_DATA_TABLE_NAME       = var.connect_data_table_name
      MAPPING_TABLE_NAME            = local.mapping_table_name
      MAPPING_S3_BUCKET             = local.export_bucket_name
      MAPPING_S3_KEY                = local.mapping_s3_key
      ARCHIVE_AFTER_IMPORT          = tostring(local.archive_after_import)
      ARCHIVE_ROOT                  = var.archive_root
      PLAN_PREFIX                   = local.plan_prefix
      ROLLBACK_ON_FAILURE           = tostring(var.rollback_on_failure)
      PREFLIGHT                     = tostring(var.preflight)
      CREATE_VERSION_BEFORE_UPDATE  = tostring(var.create_version_before_update)
      RELEASE_ALIAS_NAME            = var.release_alias_name
      IMPORT_UNPUBLISHED            = tostring(var.import_unpublished)
      ALLOWED_OVERRIDE_ACCOUNTS     = join(",", var.allowed_override_accounts)
      METRICS_NAMESPACE             = var.metrics_namespace
      SNS_NOTIFICATION_TOPIC_ARN    = aws_sns_topic.import_notifications.arn
      FORCE_IMPORT_WITH_DUMMIES     = tostring(var.force_import_with_dummies)
      STRICT_NO_RANDOM_SUBSTITUTION = tostring(var.strict_no_random_substitution)
      STRIP_DATA_TABLE_BLOCKS       = tostring(var.strip_data_table_blocks)
      STRIP_MODULE_INVALID_BLOCKS   = tostring(var.strip_module_invalid_blocks)
      DUMP_INVALID_MODULE_CONTENT   = tostring(var.dump_invalid_module_content)
      DUMP_INVALID_MODULE_TO_LOGS   = tostring(var.dump_invalid_module_to_logs)
      # The importer ZIP does not bundle bitbucket_publisher, so Git push-back stays off.
      BITBUCKET_PUSH_ENABLED = "false"
      LOG_LEVEL              = var.log_level
      LOG_FORMAT             = "json"
      NO_PROXY               = var.no_proxy
    },
    local.proxy_env,
  )

  importer_env = { for k, v in local.importer_env_all : k => v if v != "" }
}

module "importer" {
  source = "../modules/lambda_function"

  function_name        = "${var.name_prefix}-${var.target_env}-flow-importer"
  description          = "Imports exported Connect templates from ${var.source_env} into the ${var.target_env} instance."
  account_id           = local.account_id
  handler              = "lambda_handler.handler"
  runtime              = var.lambda_runtime
  architecture         = var.lambda_architecture
  package_path         = var.importer_package_path
  timeout_seconds      = var.importer_timeout_seconds
  memory_mb            = var.importer_memory_mb
  reserved_concurrency = var.importer_reserved_concurrency
  # A failed import already reports per resource and keeps the object in place
  # for the next run; blind async retries would only repeat the same failure.
  async_retry_attempts = 0
  environment          = local.importer_env
  policy_json          = data.aws_iam_policy_document.importer.json

  alarm_actions     = local.alarm_actions
  metric_alarms     = ["ResourcesFailed", "ResourcesRolledBack", "LeftoverStubs"]
  metrics_namespace = var.metrics_namespace

  permissions_boundary_arn = var.permissions_boundary_arn
  kms_key_arn              = var.kms_key_arn
  log_retention_days       = var.log_retention_days
  subnet_ids               = var.vpc_subnet_ids
  security_group_ids       = var.vpc_security_group_ids
}
