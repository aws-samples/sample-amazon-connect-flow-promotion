# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Alarms (enable_alarms). The exporter's alarms (Lambda errors, DLQ messages,
# ExportFailures, GitPublishFailures, BulkExportIncomplete) notify one topic:
# '<name_prefix>-<source_env>-alarms' created here, or alarm_topic_arn.
# ---------------------------------------------------------------------------
module "alarm_topic" {
  source = "../modules/alarm_topic"
  count  = var.enable_alarms && var.alarm_topic_arn == null ? 1 : 0

  name              = "${var.name_prefix}-${var.source_env}-alarms"
  account_id        = local.account_id
  alarm_name_prefix = "${var.name_prefix}-${var.source_env}-"
  kms_key_arn       = var.kms_key_arn
  emails            = var.alarm_emails
}

locals {
  alarm_topic_arn = var.enable_alarms ? (var.alarm_topic_arn != null ? var.alarm_topic_arn : module.alarm_topic[0].topic_arn) : null
  # Built from enable_alarms alone so the alarm count is known at plan time.
  alarm_actions = var.enable_alarms ? [local.alarm_topic_arn] : []
}

resource "terraform_data" "alarm_inputs" {
  lifecycle {
    precondition {
      condition     = var.alarm_topic_arn == null || length(var.alarm_emails) == 0
      error_message = "alarm_emails subscribe to the topic this stack creates; with alarm_topic_arn, subscribe to that topic where it is managed."
    }
  }
}
