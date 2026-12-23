# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

variable "function_name" {
  description = "Lambda function name (also the role / log group / DLQ name stem)."
  type        = string
}

variable "description" {
  description = "Lambda description."
  type        = string
  default     = ""
}

variable "account_id" {
  description = "Account allowed to assume the role (aws:SourceAccount)."
  type        = string
}

variable "handler" {
  description = "Handler, e.g. lambda_handler.handler."
  type        = string
}

variable "runtime" {
  description = "Lambda runtime."
  type        = string
}

variable "architecture" {
  description = "arm64 or x86_64."
  type        = string
}

variable "package_path" {
  description = "Path to the deployment ZIP."
  type        = string
}

variable "timeout_seconds" {
  description = "Timeout."
  type        = number
}

variable "memory_mb" {
  description = "Memory."
  type        = number
}

variable "reserved_concurrency" {
  description = "Reserved concurrency (-1 = unreserved)."
  type        = number
  default     = -1
}

variable "async_retry_attempts" {
  description = "Retries for async invocations before the event goes to the DLQ (0-2)."
  type        = number
  default     = 2
}

variable "environment" {
  description = "Environment variables."
  type        = map(string)
}

variable "policy_json" {
  description = "Application IAM policy (least privilege, built by the caller)."
  type        = string
}

variable "permissions_boundary_arn" {
  description = "Optional permissions boundary for the role."
  type        = string
  default     = null
}

variable "kms_key_arn" {
  description = "Optional CMK for env vars, logs and the DLQ."
  type        = string
  default     = null
}

variable "log_retention_days" {
  description = "Log retention in days."
  type        = number
  default     = 365
}

variable "subnet_ids" {
  description = "VPC subnets (empty = no VPC)."
  type        = list(string)
  default     = []
}

variable "security_group_ids" {
  description = "VPC security groups."
  type        = list(string)
  default     = []
}

variable "tags" {
  description = "Tags."
  type        = map(string)
  default     = {}
}

variable "dlq_event_source_arns" {
  description = "EventBridge rule ARNs allowed to dead-letter undeliverable events to this function's DLQ."
  type        = list(string)
  default     = []
}

variable "alarm_actions" {
  description = "SNS topic ARNs an alarm notifies. Empty = no alarms. Non-empty creates the Errors and DLQ-depth alarms plus one alarm per metric_alarms entry."
  type        = list(string)
  default     = []
}

variable "metric_alarms" {
  description = "EMF metric names (namespace metrics_namespace, dimension Function = function_name) that alarm when their 5-minute Sum is above 0."
  type        = list(string)
  default     = []
}

variable "metrics_namespace" {
  description = "CloudWatch namespace the function emits its EMF metrics to (its METRICS_NAMESPACE)."
  type        = string
  default     = "ConnectFlowPromotion"
}
