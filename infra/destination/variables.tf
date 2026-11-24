# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# DESTINATION stack: the environment flows are imported into. Deploy it on
# its own. It finds the source stack's export bucket by name (or derives the
# name from the source account/region) - see the source stack's
# `destination_stack_inputs` output.

# ---------------------------------------------------------------------------
# Naming / account
# ---------------------------------------------------------------------------
variable "aws_region" {
  description = "Region for every resource in this stack (Connect instance, importer, SNS)."
  type        = string
}

variable "allowed_account_ids" {
  description = "Optional guard: Terraform refuses to run against any other account. Empty = no guard."
  type        = list(string)
  default     = []
}

variable "name_prefix" {
  description = "Prefix for every resource name (lowercase, hyphenated), e.g. 'connect-flows'. A source stack in ANOTHER account may use a different prefix; then set source_name_prefix or export_bucket_name."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3-32 chars of lowercase letters, digits and hyphens."
  }
}

variable "source_env" {
  description = "Name of the source environment the exports come from (importer SOURCE_ENV). Must equal the source stack's source_env."
  type        = string
}

variable "target_env" {
  description = "Target environment name (importer TARGET_ENV), e.g. 'test01'."
  type        = string
}

variable "tags" {
  description = "Extra tags applied to every resource (merged with the default tags)."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------------------
# Where the SOURCE stack's export bucket is
# ---------------------------------------------------------------------------
variable "export_bucket_name" {
  description = "Name of the source stack's export bucket (its `export_bucket` output). Null = derived as '<source_name_prefix>-exports-<source_account_id>-<source_region>'."
  type        = string
  default     = null
}

variable "source_account_id" {
  description = "Account that owns the export bucket. Null = this account. Used to derive the bucket name."
  type        = string
  default     = null

  validation {
    condition     = var.source_account_id == null || can(regex("^[0-9]{12}$", coalesce(var.source_account_id, "")))
    error_message = "source_account_id must be a 12-digit account ID."
  }
}

variable "source_region" {
  description = "Region of the export bucket. Null = this stack's region. Used to derive the bucket name."
  type        = string
  default     = null
}

variable "source_name_prefix" {
  description = "name_prefix the source stack was deployed with. Null = this stack's name_prefix. Used to derive the bucket name."
  type        = string
  default     = null
}

variable "source_connect_instance_id" {
  description = "Optional: the source Connect instance ID, only to fail the plan if it equals the target (import -> export loop guard across stacks)."
  type        = string
  default     = null
}

variable "export_prefix" {
  description = "Prefix the exporter writes under. Must equal the source stack's export_prefix."
  type        = string
  default     = "connect-exports"
}

variable "archive_root" {
  description = "Importer ARCHIVE_ROOT (processed objects are moved under this prefix). Must equal the source stack's archive_root."
  type        = string
  default     = "archive"
}

# ---------------------------------------------------------------------------
# Amazon Connect (target instance)
# ---------------------------------------------------------------------------
variable "create_connect_instance" {
  description = "Create the target Connect instance. Set false to use an existing one via target_connect_instance_id."
  type        = bool
  default     = true
}

variable "target_connect_instance_id" {
  description = "Existing TARGET instance ID (used only when create_connect_instance = false)."
  type        = string
  default     = null
}

variable "connect_instance_alias_suffix" {
  description = "Suffix making the globally unique Connect instance alias unique (e.g. a short account or team tag). Alias is '<name_prefix>-<target_env>-<suffix>'."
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
# Mapping store
# ---------------------------------------------------------------------------
variable "mapping_storage" {
  description = "Importer MAPPING_STORAGE: connect_data_table | parameter_store | dynamodb | s3 (s3 uses the source stack's export bucket)."
  type        = string
  default     = "parameter_store"

  validation {
    condition     = contains(["connect_data_table", "parameter_store", "dynamodb", "s3"], var.mapping_storage)
    error_message = "mapping_storage must be connect_data_table, parameter_store, dynamodb or s3."
  }
}

variable "connect_data_table_name" {
  description = "Importer CONNECT_DATA_TABLE_NAME (MAPPING_STORAGE = connect_data_table; the Data Table itself is created in Connect, not by Terraform)."
  type        = string
  default     = ""
}

variable "deletion_protection" {
  description = "Deletion protection on stateful resources (DynamoDB mapping table)."
  type        = bool
  default     = true
}

variable "kms_key_arn" {
  description = "Optional customer-managed KMS key for logs, SNS, SQS and DynamoDB. Null = AWS-managed keys."
  type        = string
  default     = null
}

# ---------------------------------------------------------------------------
# Importer Lambda
# ---------------------------------------------------------------------------
variable "importer_package_path" {
  description = "Path to the importer ZIP built by infra/scripts/package_lambdas.sh."
  type        = string
  default     = "../build/contact-flow-importer.zip"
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

variable "importer_timeout_seconds" {
  description = "Importer timeout (a 5-pass batch can need the full 15 minutes)."
  type        = number
  default     = 900
}

variable "importer_memory_mb" {
  description = "Importer memory."
  type        = number
  default     = 1024
}

variable "importer_reserved_concurrency" {
  description = "Reserved concurrency for the importer (1 avoids two imports racing on one instance). -1 = unreserved."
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

variable "no_proxy" {
  description = "NO_PROXY passed to the importer (it EXTENDS this value)."
  type        = string
  default     = ""
}

# ---------------------------------------------------------------------------
# Importer behaviour / triggers
# ---------------------------------------------------------------------------
variable "enable_s3_import_trigger" {
  description = "Invoke the importer on every new export object (continuous promotion). Only possible when the export bucket is in THIS account and region; this stack then owns the bucket's notification configuration."
  type        = bool
  default     = false
}

variable "import_schedule_expression" {
  description = "EventBridge schedule for batch imports, e.g. 'rate(1 day)'. Null = no schedule. Works across accounts and regions."
  type        = string
  default     = null
}

variable "import_max_flows" {
  description = "max_flows sent by the scheduled batch import."
  type        = number
  default     = 100
}

variable "archive_after_import" {
  description = "Importer ARCHIVE_AFTER_IMPORT."
  type        = bool
  default     = true
}

variable "force_import_with_dummies" {
  description = "Importer FORCE_IMPORT_WITH_DUMMIES."
  type        = bool
  default     = false
}

variable "strict_no_random_substitution" {
  description = "Importer STRICT_NO_RANDOM_SUBSTITUTION."
  type        = bool
  default     = true
}

variable "strip_data_table_blocks" {
  description = "Importer STRIP_DATA_TABLE_BLOCKS."
  type        = bool
  default     = false
}

variable "strip_module_invalid_blocks" {
  description = "Importer STRIP_MODULE_INVALID_BLOCKS."
  type        = bool
  default     = false
}

variable "dump_invalid_module_content" {
  description = "Importer DUMP_INVALID_MODULE_CONTENT (writes rejected module JSON under ARCHIVE_ROOT/invalid-modules/)."
  type        = bool
  default     = false
}

variable "dump_invalid_module_to_logs" {
  description = "Importer DUMP_INVALID_MODULE_TO_LOGS."
  type        = bool
  default     = false
}

variable "notification_emails" {
  description = "Email addresses subscribed to the import notification topic (each must confirm the subscription)."
  type        = list(string)
  default     = []
}

# ---------------------------------------------------------------------------
# Pipeline-promotion model: this account owns its import bucket
# ---------------------------------------------------------------------------
variable "create_import_bucket" {
  description = "Create a private import bucket in THIS account and have the importer read it, instead of reading the source stack's bucket. Use this when a promotion pipeline (or anything else) delivers the templates; the source account then needs no access to this one."
  type        = bool
  default     = false
}

variable "import_bucket_name" {
  description = "Import bucket name. Null = '<name_prefix>-imports-<account_id>-<region>'. Used only with create_import_bucket."
  type        = string
  default     = null
}

variable "archive_expiration_days" {
  description = "Days before archived objects in the import bucket expire. 0 = never."
  type        = number
  default     = 90
}

variable "noncurrent_version_expiration_days" {
  description = "Days before non-current object versions in the import bucket expire."
  type        = number
  default     = 30
}

variable "force_destroy_buckets" {
  description = "Allow 'terraform destroy' to delete a non-empty import bucket (test accounts only)."
  type        = bool
  default     = false
}

variable "pipeline_account_ids" {
  description = "Accounts whose promotion pipeline may deliver templates here. Creates the '<name_prefix>-<target_env>-promotion' role (write to the import bucket + invoke the importer, nothing else), assumable only by roles named '<name_prefix>-<target_env>-promote-*' in these accounts. Empty = no role."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for a in var.pipeline_account_ids : can(regex("^[0-9]{12}$", a))])
    error_message = "pipeline_account_ids must be 12-digit account IDs."
  }
}
