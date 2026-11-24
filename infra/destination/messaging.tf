# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Import notifications (importer SNS_NOTIFICATION_TOPIC_ARN)
# ---------------------------------------------------------------------------
resource "aws_sns_topic" "import_notifications" {
  name              = "${var.name_prefix}-import-notifications"
  kms_master_key_id = coalesce(var.kms_key_arn, "alias/aws/sns")
}

data "aws_iam_policy_document" "import_notifications" {
  statement {
    sid       = "OwnerAccountOnly"
    actions   = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
    resources = [aws_sns_topic.import_notifications.arn]
    principals {
      type        = "AWS"
      identifiers = ["arn:${local.partition}:iam::${local.account_id}:root"]
    }
  }

  statement {
    sid       = "DenyInsecureTransport"
    effect    = "Deny"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.import_notifications.arn]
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

resource "aws_sns_topic_policy" "import_notifications" {
  arn    = aws_sns_topic.import_notifications.arn
  policy = data.aws_iam_policy_document.import_notifications.json
}

resource "aws_sns_topic_subscription" "email" {
  for_each = toset(var.notification_emails)

  topic_arn = aws_sns_topic.import_notifications.arn
  protocol  = "email"
  endpoint  = each.value
}
