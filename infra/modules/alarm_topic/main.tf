# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

data "aws_partition" "current" {}
data "aws_region" "current" {}

# ---------------------------------------------------------------------------
# Alarm topic for one stack. It is always encrypted with a customer-managed
# key: CloudWatch cannot publish to a topic encrypted with the AWS-managed
# aws/sns key (that key policy cannot grant cloudwatch.amazonaws.com), so the
# alarms would fail silently. kms_key_arn = null creates a key whose policy
# admits CloudWatch for this stack's alarms only.
# ---------------------------------------------------------------------------
locals {
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region
  create_key = var.kms_key_arn == null
  key_arn    = local.create_key ? aws_kms_key.alarms[0].arn : var.kms_key_arn

  # Only alarms of this stack (their names start with alarm_name_prefix) may
  # publish, so no other alarm in the account can use the topic or the key.
  alarm_source_arn = "arn:${local.partition}:cloudwatch:${local.region}:${var.account_id}:alarm:${var.alarm_name_prefix}*"

  # Key policy ("Resource": "*" in a key policy means this key).
  key_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Key administration stays with the account; IAM policies grant use.
        Sid       = "AccountAdministration"
        Effect    = "Allow"
        Principal = { AWS = "arn:${local.partition}:iam::${var.account_id}:root" }
        Action    = "kms:*"
        Resource  = "*"
      },
      {
        # Publishing to an encrypted topic needs a data key; SNS requests it on
        # behalf of the publisher. Source conditions stop any other account's
        # alarms (confused deputy) from using the key.
        Sid       = "CloudWatchAlarmsPublish"
        Effect    = "Allow"
        Principal = { Service = "cloudwatch.amazonaws.com" }
        Action    = ["kms:Decrypt", "kms:GenerateDataKey*"]
        Resource  = "*"
        Condition = {
          StringEquals = { "aws:SourceAccount" = var.account_id }
          ArnLike      = { "aws:SourceArn" = local.alarm_source_arn }
        }
      },
    ]
  })
}

resource "aws_kms_key" "alarms" {
  count = local.create_key ? 1 : 0

  description             = "${var.name}: encrypts the alarm notification topic"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  tags                    = var.tags

  policy = local.key_policy
}

resource "aws_kms_alias" "alarms" {
  count = local.create_key ? 1 : 0

  name          = "alias/${var.name}"
  target_key_id = aws_kms_key.alarms[0].key_id
}

resource "aws_sns_topic" "this" {
  name              = var.name
  kms_master_key_id = local.key_arn
  tags              = var.tags
}

data "aws_iam_policy_document" "this" {
  statement {
    sid       = "OwnerAccountOnly"
    actions   = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
    resources = [aws_sns_topic.this.arn]
    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${var.account_id}:root"]
    }
  }

  # The account-root statement does not cover a service principal, so
  # CloudWatch gets its own grant, limited to this stack's alarms.
  statement {
    sid       = "CloudWatchAlarmsPublish"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.this.arn]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = [local.alarm_source_arn]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.this.arn]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_sns_topic_policy" "this" {
  arn    = aws_sns_topic.this.arn
  policy = data.aws_iam_policy_document.this.json
}

resource "aws_sns_topic_subscription" "email" {
  for_each = toset(var.emails)

  topic_arn = aws_sns_topic.this.arn
  protocol  = "email"
  endpoint  = each.value
}
