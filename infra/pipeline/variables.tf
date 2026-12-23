# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# PIPELINE stack: promotes selected flows / modules / views from the CodeCommit
# repository (committed to by the exporter when the source stack has enable_codecommit)
# into one or more
# environments. Deploy it in the account that holds the repository. Each
# environment is reached ONLY through its own promotion role (created by that
# environment's destination stack), so no environment needs access to another.

variable "aws_region" {
  description = "Region of the repository and the pipelines."
  type        = string
}

variable "allowed_account_ids" {
  description = "Optional guard: Terraform refuses to run against any other account. Empty = no guard."
  type        = list(string)
  default     = []
}

variable "name_prefix" {
  description = "Prefix for every resource name (lowercase, hyphenated). Must equal the destination stacks' name_prefix unless an environment overrides it."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,30}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3-32 chars of lowercase letters, digits and hyphens."
  }
}

variable "source_env" {
  description = "Name of the environment the repository was exported from (the importer's SOURCE_ENV). Must equal the source stack's source_env."
  type        = string
}

variable "tags" {
  description = "Extra tags applied to every resource."
  type        = map(string)
  default     = {}
}

variable "repository_name" {
  description = "CodeCommit repository to promote from (the source stack's `repo_name` output)."
  type        = string
}

variable "repository_branch" {
  description = <<-EOT
    Branch the pipelines read. An execution takes the branch HEAD unless it is pinned to a commit,
    which is how the exact commit another environment got is promoted:
      aws codepipeline start-pipeline-execution --name <pipeline> --source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<sha> --variables name=RELEASE,value=<release>
  EOT
  type        = string
  default     = "main"
}

variable "environments" {
  description = <<-EOT
    Target environments, keyed by target_env (e.g. "test01", "staging", "prod").
    Everything but account_id and region has a default derived from name_prefix, so the
    destination stack's `promotion_settings` output maps straight onto an entry.

    promote_after             another key of this map: every template promoted here must first have
                              been promoted, identical (SHA-256 of the Git document), to that
                              environment (the promotions table records it). Pin the execution to the
                              commit that environment got: start-pipeline-execution --source-revisions
                              actionName=Source,revisionType=COMMIT_ID,revisionValue=<sha>
    require_distinct_approver the approver must not be the principal that started the execution
                              (needs require_approval)
    allow_unpublished         allow templates whose status is SAVED (drafts never published in the
                              source); the importer must also set IMPORT_UNPUBLISHED
  EOT
  type = map(object({
    account_id                = string
    region                    = string
    name_prefix               = optional(string) # destination stack's name_prefix, if different
    import_bucket             = optional(string) # default <prefix>-imports-<account>-<region>
    importer_function         = optional(string) # default <prefix>-<env>-flow-importer
    promotion_role            = optional(string) # default arn:<partition>:iam::<account>:role/<prefix>-<env>-promotion
    export_prefix             = optional(string, "connect-exports")
    require_approval          = optional(bool, true) # manual approval before anything is delivered
    require_distinct_approver = optional(bool, false)
    promote_after             = optional(string)
    allow_unpublished         = optional(bool, false)
  }))

  validation {
    condition     = alltrue([for k, e in var.environments : can(regex("^[0-9]{12}$", e.account_id))])
    error_message = "Each environment needs a 12-digit account_id."
  }

  validation {
    condition     = alltrue([for k, e in var.environments : e.promote_after == null || (contains(keys(var.environments), coalesce(e.promote_after, "-")) && e.promote_after != k)])
    error_message = "promote_after must name another environment of this map."
  }

  validation {
    condition     = alltrue([for k, e in var.environments : e.require_approval || !e.require_distinct_approver])
    error_message = "require_distinct_approver needs require_approval = true."
  }
}

variable "deletion_protection" {
  description = "Deletion protection on the promotions table (the record the promote_after order gates read)."
  type        = bool
  default     = true
}

variable "approval_notification_topic_arn" {
  description = "Optional SNS topic notified when an approval is waiting."
  type        = string
  default     = null
}

variable "artifact_retention_days" {
  description = "Days pipeline artifacts are kept."
  type        = number
  default     = 30
}

variable "force_destroy_buckets" {
  description = "Allow 'terraform destroy' to delete the non-empty artifact bucket (test accounts only)."
  type        = bool
  default     = false
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the promotion builds."
  type        = number
  default     = 365
}

variable "permissions_boundary_arn" {
  description = "Optional IAM permissions boundary for the pipeline and build roles."
  type        = string
  default     = null
}

variable "kms_key_arn" {
  description = "Existing customer-managed KMS key for the build logs, the CodeBuild project, the artifact store/bucket and the promotions table. Null = use the key this stack creates (create_kms_key)."
  type        = string
  default     = null
}

variable "create_kms_key" {
  description = "Create a customer-managed KMS key (rotation on) when kms_key_arn is null. false = AWS-managed keys and SSE-S3."
  type        = bool
  default     = true
}

variable "kms_deletion_window_days" {
  description = "Waiting period before the created KMS key is deleted after 'terraform destroy' (7-30)."
  type        = number
  default     = 30

  validation {
    condition     = var.kms_deletion_window_days >= 7 && var.kms_deletion_window_days <= 30
    error_message = "kms_deletion_window_days must be between 7 and 30."
  }
}
