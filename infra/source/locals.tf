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
      Stack       = "source"
      SourceEnv   = var.source_env
    },
    var.tags,
  )

  alias_suffix = var.connect_instance_alias_suffix != "" ? "-${var.connect_instance_alias_suffix}" : ""

  source_instance_id  = var.create_connect_instance ? module.connect_source[0].instance_id : coalesce(var.source_connect_instance_id, "unset")
  source_instance_arn = "arn:${local.partition}:connect:${local.region}:${local.account_id}:instance/${local.source_instance_id}"

  export_bucket_name = coalesce(var.export_bucket_name, "${var.name_prefix}-exports-${local.account_id}-${local.region}")

  # Prefix the importer's optional S3 mapping store writes to (any target_env).
  mapping_s3_prefix = "connect-flow-promotion/flow-mappings"

  destination_name_prefix = coalesce(var.destination_name_prefix, var.name_prefix)

  # Exactly one importer role per destination environment. Accounts other than
  # this one need a bucket-policy grant; same-account reads are granted by the
  # importer's own IAM policy alone. Every listed role (any account) is
  # denied writes in the bucket policy.
  destination_importers = {
    for env, account in var.destination_environments : env => {
      account_id  = account
      role_arn    = "arn:${local.partition}:iam::${account}:role/${local.destination_name_prefix}-${env}-flow-importer-role"
      mapping_key = "${local.mapping_s3_prefix}/${env}.json"
      sid         = replace(env, "/[^A-Za-z0-9]/", "")
    }
  }
  cross_account_importers = { for env, d in local.destination_importers : env => d if d.account_id != local.account_id }

  # Deprecated destination_account_ids: read-only grant to a role-name pattern.
  cross_account_ids = toset([for a in var.destination_account_ids : a if a != local.account_id])

  bitbucket_secret_name = (
    var.bitbucket.secret_name != "" ? var.bitbucket.secret_name : "${var.name_prefix}/bitbucket/credentials"
  )
  bitbucket_secret_arn = (
    var.bitbucket.enabled
    ? (var.bitbucket.create_secret ? aws_secretsmanager_secret.bitbucket[0].arn : data.aws_secretsmanager_secret.bitbucket[0].arn)
    : null
  )
}
