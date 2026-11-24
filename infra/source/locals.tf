# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

locals {
  account_id = data.aws_caller_identity.current.account_id
  partition  = data.aws_partition.current.partition
  region     = data.aws_region.current.name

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
  # Accounts other than this one need a bucket-policy grant; same-account
  # access is granted by the importer's own IAM policy alone.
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
