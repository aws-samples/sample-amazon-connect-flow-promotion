# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

output "target_connect_instance_id" {
  description = "Target (imported-into) Connect instance ID."
  value       = local.target_instance_id
}

output "connect_access_url" {
  description = "Console URL of the created instance (null when an existing instance is used)."
  value       = var.create_connect_instance ? "https://${module.connect_target[0].instance_alias}.my.connect.aws" : null
}

output "export_bucket" {
  description = "Export bucket this importer reads (owned by the source stack)."
  value       = local.export_bucket_name
}

output "importer_function_name" {
  description = "Importer Lambda."
  value       = module.importer.function_name
}

output "importer_role_arn" {
  description = "Importer execution role (for a source-stack bucket policy in another account)."
  value       = module.importer.role_arn
}

output "importer_dlq_arn" {
  description = "DLQ for failed async importer invocations."
  value       = module.importer.dlq_arn
}

output "import_notification_topic_arn" {
  description = "SNS topic receiving import summaries."
  value       = aws_sns_topic.import_notifications.arn
}

output "alarm_topic_arn" {
  description = "SNS topic the importer alarms notify (null when enable_alarms = false)."
  value       = local.alarm_topic_arn
}

output "promotion_trusted_role_arns" {
  description = "Exact pipeline role ARNs the promotion role trusts (the pipeline stack must create its CodeBuild role with this name)."
  value       = sort(values(local.pipeline_role_arns))
}

output "batch_import_test_payload" {
  description = "Payload for a manual batch import (aws lambda invoke --payload ...)."
  value = jsonencode({
    action     = "batch_import"
    source_env = var.source_env
    max_flows  = var.import_max_flows
  })
}

output "import_bucket" {
  description = "Bucket this importer reads (its own import bucket when create_import_bucket = true)."
  value       = local.export_bucket_name
}

output "promotion_role_arn" {
  description = "Role the promotion pipeline assumes to deliver templates here (null when pipeline_account_ids is empty)."
  value       = length(local.pipeline_accounts) > 0 ? aws_iam_role.promotion[0].arn : null
}

output "promotion_settings" {
  description = "Values for this environment's entry in the pipeline stack's `environments` map."
  value = {
    account_id        = local.account_id
    region            = local.region
    target_env        = var.target_env
    import_bucket     = local.export_bucket_name
    importer_function = module.importer.function_name
    export_prefix     = var.export_prefix
    promotion_role    = length(local.pipeline_accounts) > 0 ? aws_iam_role.promotion[0].arn : null
  }
}
