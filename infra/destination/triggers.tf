# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Importer triggers (both optional)
# ---------------------------------------------------------------------------
# 1. Every new export object -> import (continuous promotion). Only possible
#    when the bucket is in this account and region; the notification
#    configuration is owned by this stack, so the source stack must not set one.
resource "aws_lambda_permission" "importer_from_s3" {
  count          = var.enable_s3_import_trigger ? 1 : 0
  statement_id   = "AllowExportBucket"
  action         = "lambda:InvokeFunction"
  function_name  = module.importer.function_name
  principal      = "s3.amazonaws.com"
  source_arn     = local.export_bucket_arn
  source_account = local.bucket_account_id
}

resource "aws_s3_bucket_notification" "exports" {
  count  = var.enable_s3_import_trigger ? 1 : 0
  bucket = local.export_bucket_name

  lambda_function {
    lambda_function_arn = module.importer.function_arn
    events              = ["s3:ObjectCreated:*"]
    # Only exporter output; archive copies and diagnostics live under archive_root.
    filter_prefix = "${var.export_prefix}/"
    filter_suffix = ".json"
  }

  depends_on = [aws_lambda_permission.importer_from_s3]
}

# 2. Scheduled batch import of the whole source environment.
resource "aws_cloudwatch_event_rule" "batch_import" {
  count               = var.import_schedule_expression != null ? 1 : 0
  name                = "${var.name_prefix}-${var.target_env}-batch-import"
  description         = "Scheduled batch import ${var.source_env} -> ${var.target_env}."
  schedule_expression = var.import_schedule_expression
}

resource "aws_cloudwatch_event_target" "batch_import" {
  count = var.import_schedule_expression != null ? 1 : 0
  rule  = aws_cloudwatch_event_rule.batch_import[0].name
  arn   = module.importer.function_arn
  input = jsonencode({
    action     = "batch_import"
    source_env = var.source_env
    max_flows  = var.import_max_flows
  })
}

resource "aws_lambda_permission" "importer_from_schedule" {
  count         = var.import_schedule_expression != null ? 1 : 0
  statement_id  = "AllowBatchImportSchedule"
  action        = "lambda:InvokeFunction"
  function_name = module.importer.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.batch_import[0].arn
}
