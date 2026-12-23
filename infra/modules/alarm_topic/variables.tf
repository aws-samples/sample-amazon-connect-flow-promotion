# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

variable "name" {
  description = "Topic name (also the created key's alias), e.g. '<prefix>-<env>-alarms'."
  type        = string
}

variable "account_id" {
  description = "Account that owns the topic and the alarms (aws:SourceAccount)."
  type        = string
}

variable "alarm_name_prefix" {
  description = "Only alarms whose names start with this prefix may publish to the topic (and use the created key)."
  type        = string
}

variable "kms_key_arn" {
  description = "Customer-managed key for the topic. Its key policy must let cloudwatch.amazonaws.com use kms:Decrypt and kms:GenerateDataKey*. Null = create one."
  type        = string
  default     = null
}

variable "emails" {
  description = "Email addresses subscribed to the topic (each must confirm the subscription)."
  type        = list(string)
  default     = []
}

variable "tags" {
  description = "Tags."
  type        = map(string)
  default     = {}
}
