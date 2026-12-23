# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

output "topic_arn" {
  description = "Alarm topic ARN."
  value       = aws_sns_topic.this.arn
}

output "kms_key_arn" {
  description = "Key encrypting the topic (the created key, or kms_key_arn)."
  value       = local.key_arn
}

output "kms_key_policy" {
  description = "Key policy of the created key (null when kms_key_arn was given)."
  value       = local.create_key ? local.key_policy : null
}
