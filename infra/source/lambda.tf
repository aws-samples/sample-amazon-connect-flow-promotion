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

  exporter_env_all = merge(
    {
      S3_BUCKET                       = aws_s3_bucket.exports.bucket
      S3_PREFIX                       = var.export_prefix
      INFRA_ENV                       = var.source_env
      ENABLE_ARN_SUBSTITUTION         = "true"
      STRICT_ARN_SUBSTITUTION         = tostring(var.strict_arn_substitution)
      MIRROR_DELETIONS                = tostring(var.mirror_deletions)
      LOG_LEVEL                       = var.log_level
      BULK_EXPORT_TRIGGER_NAME        = var.bulk_trigger_names.flow
      MODULE_BULK_EXPORT_TRIGGER_NAME = var.bulk_trigger_names.module
      VIEW_BULK_EXPORT_TRIGGER_NAME   = var.bulk_trigger_names.view
      BITBUCKET_PUSH_ENABLED          = tostring(var.bitbucket.enabled)
      ARCHIVE_ROOT                    = var.archive_root
      ARCHIVE_SUPERSEDED_EXPORTS      = tostring(var.archive_superseded_exports)
      GIT_PUBLISH_REQUIRED            = tostring(var.git_publish_required)
      BULK_EXPORT_CONTINUATION        = tostring(var.bulk_export_continuation)
      METRICS_NAMESPACE               = var.metrics_namespace
    },
    var.bitbucket.enabled ? {
      BITBUCKET_BASE_URL         = var.bitbucket.base_url
      BITBUCKET_PROJECT          = var.bitbucket.project
      BITBUCKET_REPO             = var.bitbucket.repo
      BITBUCKET_BRANCH           = var.bitbucket.branch
      BITBUCKET_SSL_VERIFY       = var.bitbucket.ssl_verify
      BITBUCKET_GIT_AUTHOR       = var.bitbucket.git_author
      BITBUCKET_AUTH_SECRET_NAME = local.bitbucket_secret_name
    } : {},
    var.enable_codecommit ? {
      CODECOMMIT_REPOSITORY = local.repo_name
      CODECOMMIT_BRANCH     = var.repo_branch
    } : {},
    local.proxy_env,
  )

  exporter_env = { for k, v in local.exporter_env_all : k => v if v != "" }

  # CONNECT_INSTANCE_ID is the default and only allowed instance for {"action": "bulk_export"}
  # (the reconciliation schedule). It is added after the filter: a created instance's ID is
  # unknown until apply, and an unknown value would make every key of the filtered map unknown.
  exporter_environment = merge(local.exporter_env, { CONNECT_INSTANCE_ID = local.source_instance_id })

  # EventBridge rules whose undeliverable events may land in the exporter's DLQ.
  exporter_dlq_event_sources = concat(aws_cloudwatch_event_rule.connect_changes[*].arn, aws_cloudwatch_event_rule.reconcile[*].arn)
}

module "exporter" {
  source = "../modules/lambda_function"

  function_name         = local.exporter_function_name
  description           = "Exports Connect flows/modules/views of the ${var.source_env} instance to S3 (and Git) as portable templates."
  account_id            = local.account_id
  handler               = "lambda_handler.handler"
  runtime               = var.lambda_runtime
  architecture          = var.lambda_architecture
  package_path          = var.exporter_package_path
  timeout_seconds       = var.exporter_timeout_seconds
  memory_mb             = var.exporter_memory_mb
  reserved_concurrency  = var.exporter_reserved_concurrency
  environment           = local.exporter_environment
  policy_json           = data.aws_iam_policy_document.exporter.json
  dlq_event_source_arns = local.exporter_dlq_event_sources

  alarm_actions     = local.alarm_actions
  metric_alarms     = ["ExportFailures", "GitPublishFailures", "BulkExportIncomplete"]
  metrics_namespace = var.metrics_namespace

  permissions_boundary_arn = var.permissions_boundary_arn
  kms_key_arn              = var.kms_key_arn
  log_retention_days       = var.log_retention_days
  subnet_ids               = var.vpc_subnet_ids
  security_group_ids       = var.vpc_security_group_ids
}
