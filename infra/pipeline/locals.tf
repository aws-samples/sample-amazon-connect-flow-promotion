# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.region

  tags = merge(
    {
      Application = var.name_prefix
      ManagedBy   = "terraform"
      Stack       = "pipeline"
      SourceEnv   = var.source_env
    },
    var.tags,
  )

  repo_arn = "arn:${local.partition}:codecommit:${local.region}:${local.account_id}:${var.repository_name}"

  # Per-environment values with derived defaults (same conventions as the destination stack).
  envs = {
    for key, e in var.environments : key => {
      account_id                = e.account_id
      dest_prefix               = coalesce(e.name_prefix, var.name_prefix)
      region                    = e.region
      export_prefix             = e.export_prefix
      require_approval          = e.require_approval
      require_distinct_approver = e.require_distinct_approver
      promote_after             = e.promote_after
      allow_unpublished         = e.allow_unpublished
      import_bucket             = coalesce(e.import_bucket, "${coalesce(e.name_prefix, var.name_prefix)}-imports-${e.account_id}-${e.region}")
      importer_function         = coalesce(e.importer_function, "${coalesce(e.name_prefix, var.name_prefix)}-${key}-flow-importer")
      promotion_role            = coalesce(e.promotion_role, "arn:${local.partition}:iam::${e.account_id}:role/${coalesce(e.name_prefix, var.name_prefix)}-${key}-promotion")
      # Built from names (not resource attributes) so the build role can be scoped to its own
      # pipeline and approval action without a dependency cycle.
      pipeline_name       = "${var.name_prefix}-promote-${key}"
      pipeline_arn        = "arn:${local.partition}:codepipeline:${local.region}:${local.account_id}:${var.name_prefix}-promote-${key}"
      approval_action_arn = "arn:${local.partition}:codepipeline:${local.region}:${local.account_id}:${var.name_prefix}-promote-${key}/Approve/Approve"
    }
  }
}
