# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# SOURCE stack: the environment whose Connect flows are exported.
# Deploy it on its own; the destination stack only needs the export bucket
# name (see outputs) and, across accounts, the account ID granted below.

# ---------------------------------------------------------------------------
# Naming / account
# ---------------------------------------------------------------------------
variable "aws_region" {
  description = "Region for every resource in this stack (Connect instance, exporter, export bucket)."
  type        = string
}

variable "allowed_account_ids" {
  description = "Optional guard: Terraform refuses to run against any other account. Empty = no guard."
  type        = list(string)
  default     = []
}

variable "name_prefix" {
  description = "Prefix for every resource name (lowercase, hyphenated), e.g. 'connect-flows'."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3-32 chars of lowercase letters, digits and hyphens."
  }
}

variable "source_env" {
  description = "Source environment name (exporter INFRA_ENV), e.g. 'dev01'. The destination stack must use the same value as its source_env."
  type        = string
}

variable "tags" {
  description = "Extra tags applied to every resource (merged with the default tags)."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------------------
# Sharing the export bucket with the destination stack
# ---------------------------------------------------------------------------
variable "destination_environments" {
  description = <<-EOT
    Destination stacks that read this bucket, as target_env => account ID. Each gets a
    bucket-policy grant for exactly its importer role '<destination_name_prefix>-<env>-flow-importer-role':
    read-only on the export prefix, plus read/write on its own mapping document
    'connect-flow-promotion/flow-mappings/<env>.json'. The bucket policy also denies those roles
    any write or delete under the export prefix and archive root, in any account, so a
    lower environment can never change what a higher one imports. Same-account entries get
    only that deny (their own IAM policy grants the reads).
  EOT
  type        = map(string)
  default     = {}

  validation {
    condition     = alltrue([for env, a in var.destination_environments : can(regex("^[0-9]{12}$", a))])
    error_message = "destination_environments values must be 12-digit account IDs."
  }

  validation {
    condition     = alltrue([for env in keys(var.destination_environments) : can(regex("^[A-Za-z0-9][A-Za-z0-9_-]*$", env))])
    error_message = "destination_environments keys are target_env names: letters, digits, '-' and '_'."
  }

  validation {
    # Statement IDs are derived from the env names with '-' and '_' removed.
    condition     = length(distinct([for env in keys(var.destination_environments) : replace(env, "/[^A-Za-z0-9]/", "")])) == length(var.destination_environments)
    error_message = "destination_environments keys must stay distinct with '-' and '_' removed."
  }
}

variable "destination_account_ids" {
  description = "DEPRECATED: use destination_environments. Accounts whose importer roles matching '<destination_name_prefix>-*-flow-importer-role' may list and read the export prefix (read-only; no archive or mapping writes). Only other accounts get a grant; the current account is ignored."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for a in var.destination_account_ids : can(regex("^[0-9]{12}$", a))])
    error_message = "destination_account_ids must be 12-digit account IDs."
  }
}

variable "destination_name_prefix" {
  description = "name_prefix used by the destination stack (its importer role is '<prefix>-<target_env>-flow-importer-role'). Null = same as name_prefix."
  type        = string
  default     = null
}

# ---------------------------------------------------------------------------
# Amazon Connect (source instance)
# ---------------------------------------------------------------------------
variable "create_connect_instance" {
  description = "Create the source Connect instance. Set false to use an existing one via source_connect_instance_id."
  type        = bool
  default     = true
}

variable "source_connect_instance_id" {
  description = "Existing SOURCE instance ID (used only when create_connect_instance = false)."
  type        = string
  default     = null
}

variable "connect_instance_alias_suffix" {
  description = "Suffix making the globally unique Connect instance alias unique (e.g. a short account or team tag). Alias is '<name_prefix>-<source_env>-<suffix>'."
  type        = string
  default     = ""
}

variable "connect_identity_management_type" {
  description = "CONNECT_MANAGED (test default), SAML or EXISTING_DIRECTORY."
  type        = string
  default     = "CONNECT_MANAGED"

  validation {
    condition     = contains(["CONNECT_MANAGED", "SAML", "EXISTING_DIRECTORY"], var.connect_identity_management_type)
    error_message = "connect_identity_management_type must be CONNECT_MANAGED, SAML or EXISTING_DIRECTORY."
  }
}

variable "connect_directory_id" {
  description = "Directory ID when connect_identity_management_type = EXISTING_DIRECTORY."
  type        = string
  default     = null
}

variable "connect_inbound_calls_enabled" {
  description = "Enable inbound telephony on the created instance."
  type        = bool
  default     = true
}

variable "connect_outbound_calls_enabled" {
  description = "Enable outbound telephony on the created instance."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# Export bucket
# ---------------------------------------------------------------------------
variable "export_bucket_name" {
  description = "Export bucket name. Null = '<name_prefix>-exports-<account_id>-<region>' (globally unique without hardcoding)."
  type        = string
  default     = null
}

variable "export_prefix" {
  description = "Exporter S3_PREFIX. Must equal the destination stack's export_prefix."
  type        = string
  default     = "connect-exports"
}

variable "archive_root" {
  description = "Exporter ARCHIVE_ROOT: older exports of a resource move under '<archive_root>/superseded/'. Must equal the destination stack's archive_root (the importer never imports anything under it)."
  type        = string
  default     = "archive"

  validation {
    condition     = can(regex("^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9._-]+)*$", var.archive_root))
    error_message = "archive_root must be a key prefix without leading or trailing '/' (letters, digits, '.', '_', '-', '/')."
  }
}

variable "archive_expiration_days" {
  description = "Days before archived objects expire. 0 = never."
  type        = number
  default     = 90
}

variable "noncurrent_version_expiration_days" {
  description = "Days before non-current object versions expire."
  type        = number
  default     = 30
}

variable "kms_key_arn" {
  description = "Optional customer-managed KMS key for logs, SQS, secrets and the alarm topic. Null = AWS-managed keys, plus a stack-created key for the alarm topic. When set, its key policy must let cloudwatch.amazonaws.com use kms:Decrypt and kms:GenerateDataKey* or alarm notifications are dropped. (S3 uses SSE-S3: the Lambdas request AES256 explicitly.)"
  type        = string
  default     = null
}

variable "force_destroy_buckets" {
  description = "Allow 'terraform destroy' to delete non-empty buckets (test accounts only)."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# Exporter Lambda
# ---------------------------------------------------------------------------
variable "exporter_package_path" {
  description = "Path to the exporter ZIP built by infra/scripts/package_lambdas.sh."
  type        = string
  default     = "../build/contact-flow-exporter.zip"
}

variable "lambda_runtime" {
  description = "Python runtime."
  type        = string
  default     = "python3.12"
}

variable "lambda_architecture" {
  description = "arm64 or x86_64 (the package is pure Python)."
  type        = string
  default     = "arm64"

  validation {
    condition     = contains(["arm64", "x86_64"], var.lambda_architecture)
    error_message = "lambda_architecture must be arm64 or x86_64."
  }
}

variable "exporter_timeout_seconds" {
  description = "Exporter timeout (bulk exports of a large instance take minutes)."
  type        = number
  default     = 600
}

variable "exporter_memory_mb" {
  description = "Exporter memory."
  type        = number
  default     = 512
}

variable "exporter_reserved_concurrency" {
  description = "Reserved concurrency for the exporter (1 serialises Git pushes). -1 = unreserved."
  type        = number
  default     = 1
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention."
  type        = number
  default     = 365
}

variable "log_level" {
  description = "LOG_LEVEL."
  type        = string
  default     = "INFO"
}

variable "permissions_boundary_arn" {
  description = "Optional IAM permissions boundary attached to the Lambda role (many landing zones require one)."
  type        = string
  default     = null
}

variable "vpc_subnet_ids" {
  description = "Private subnets for the Lambda. Empty = no VPC (public AWS endpoints)."
  type        = list(string)
  default     = []
}

variable "vpc_security_group_ids" {
  description = "Security groups for the Lambda (egress only is needed). Required when vpc_subnet_ids is set."
  type        = list(string)
  default     = []
}

variable "https_proxy" {
  description = "Corporate proxy (HTTPS_PROXY / HTTP_PROXY). Empty = none."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Exporter behaviour / triggers
# ---------------------------------------------------------------------------
variable "strict_arn_substitution" {
  description = "Exporter STRICT_ARN_SUBSTITUTION."
  type        = bool
  default     = true
}

variable "mirror_deletions" {
  description = "Exporter MIRROR_DELETIONS."
  type        = bool
  default     = true
}

variable "archive_superseded_exports" {
  description = "Exporter ARCHIVE_SUPERSEDED_EXPORTS: after each export, move OLDER exports of the same resource under '<archive_root>/superseded/'. false also drops the exporter's list, read, delete and archive-write S3 permissions."
  type        = bool
  default     = true
}

variable "git_publish_required" {
  description = "Exporter GIT_PUBLISH_REQUIRED: a configured Git publisher that fails fails the invocation (after the S3 write), so Lambda retries it and the DLQ keeps it."
  type        = bool
  default     = true
}

variable "bulk_export_continuation" {
  description = "Exporter BULK_EXPORT_CONTINUATION: a bulk export that nears the Lambda timeout re-invokes the exporter asynchronously to finish. true grants the exporter lambda:InvokeFunction on itself."
  type        = bool
  default     = true
}

variable "metrics_namespace" {
  description = "CloudWatch namespace of the exporter's EMF metrics (METRICS_NAMESPACE) and of the metric alarms."
  type        = string
  default     = "ConnectFlowPromotion"

  validation {
    condition     = can(regex("^[A-Za-z0-9._/#:-]{1,255}$", var.metrics_namespace)) && !startswith(var.metrics_namespace, "AWS/")
    error_message = "metrics_namespace must be 1-255 characters of letters, digits and . _ / # : - and must not start with 'AWS/'."
  }
}

variable "reconcile_schedule_expression" {
  description = "EventBridge schedule for a reconciliation bulk export of modules, views and flows (repairs S3 and Git after missed or failed change events). Null = no schedule."
  type        = string
  default     = "rate(1 day)"

  validation {
    condition     = var.reconcile_schedule_expression == null || can(regex("^(rate|cron)\\(.+\\)$", coalesce(var.reconcile_schedule_expression, "rate(1 day)")))
    error_message = "reconcile_schedule_expression must be a rate(...) or cron(...) expression, or null."
  }
}

variable "bulk_trigger_names" {
  description = "Flow names that trigger a bulk export of flows / modules / views."
  type = object({
    flow   = string
    module = string
    view   = string
  })
  default = {
    flow   = "rd-flow-bulk"
    module = "rd-module-bulk"
    view   = "rd-view-bulk"
  }
}

variable "bitbucket" {
  description = "Git publishing. enabled = false keeps the exporter S3-only. The credential secret is created EMPTY; put its value out-of-band."
  type = object({
    enabled       = bool
    base_url      = optional(string, "")
    project       = optional(string, "")
    repo          = optional(string, "")
    branch        = optional(string, "main")
    ssl_verify    = optional(string, "true")
    git_author    = optional(string, "")
    create_secret = optional(bool, true)
    secret_name   = optional(string, "")
  })
  default = {
    enabled = false
  }

  validation {
    condition     = var.bitbucket.base_url == "" || startswith(var.bitbucket.base_url, "https://")
    error_message = "bitbucket.base_url must use https:// - the access token is sent with every Git request."
  }

  validation {
    condition     = contains(["true", "false"], lower(var.bitbucket.ssl_verify)) || startswith(var.bitbucket.ssl_verify, "/")
    error_message = "bitbucket.ssl_verify must be \"true\" (default), an absolute path to a CA bundle, or \"false\" (break-glass only: disables TLS verification)."
  }
}

variable "enable_export_event_rule" {
  description = "Create the EventBridge rule CloudTrail(Connect) -> exporter for the source instance."
  type        = bool
  default     = true
}

variable "create_cloudtrail" {
  description = "Create a management-events trail. Needed only if the account has none (EventBridge only sees 'AWS API Call via CloudTrail' events from a trail)."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------------------
# AWS-native Git repository (optional): the exporter also commits to CodeCommit
# ---------------------------------------------------------------------------
variable "enable_codecommit" {
  description = "Create a CodeCommit repository and have the exporter commit every export to it (in addition to S3, and independent of Bitbucket). The repository is the reviewed, versioned source of truth a promotion pipeline reads. Needs no secret: the exporter's IAM role is the credential."
  type        = bool
  default     = false
}

variable "repo_name" {
  description = "CodeCommit repository name. Null = '<name_prefix>-flows'."
  type        = string
  default     = null
}

variable "repo_create" {
  description = "Create the repository. Set false to commit into an existing one (same account) named repo_name."
  type        = bool
  default     = true
}

variable "repo_branch" {
  description = "Branch the exporter commits to."
  type        = string
  default     = "main"
}

# ---------------------------------------------------------------------------
# Alarms
# ---------------------------------------------------------------------------
variable "enable_alarms" {
  description = "Create CloudWatch alarms for the exporter: Lambda errors, DLQ messages and the EMF metrics ExportFailures, GitPublishFailures and BulkExportIncomplete."
  type        = bool
  default     = true
}

variable "alarm_topic_arn" {
  description = "Existing SNS topic the alarms notify (it must allow cloudwatch.amazonaws.com to publish). Null = create '<name_prefix>-<source_env>-alarms'."
  type        = string
  default     = null

  validation {
    condition     = var.alarm_topic_arn == null || can(regex("^arn:aws[a-z-]*:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}$", coalesce(var.alarm_topic_arn, "-")))
    error_message = "alarm_topic_arn must be an SNS topic ARN."
  }
}

variable "alarm_emails" {
  description = "Email addresses subscribed to the created alarm topic (each must confirm the subscription). Not allowed with alarm_topic_arn."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for e in var.alarm_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "alarm_emails must be email addresses."
  }
}
