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
      Stack       = "destination"
      SourceEnv   = var.source_env
      TargetEnv   = var.target_env
    },
    var.tags,
  )

  alias_suffix = var.connect_instance_alias_suffix != "" ? "-${var.connect_instance_alias_suffix}" : ""

  target_instance_id  = var.create_connect_instance ? module.connect_target[0].instance_id : coalesce(var.target_connect_instance_id, "unset")
  target_instance_arn = "arn:${local.partition}:connect:${local.region}:${local.account_id}:instance/${local.target_instance_id}"

  # The export bucket belongs to the SOURCE stack. Its name is either given
  # or derived exactly as the source stack derives it, so a same-account /
  # same-region deployment needs no extra input.
  #
  # With create_import_bucket the importer reads a bucket OWNED BY THIS STACK
  # instead (the pipeline-promotion model: nothing here depends on the source account).
  import_bucket_name = coalesce(var.import_bucket_name, "${var.name_prefix}-imports-${local.account_id}-${local.region}")
  bucket_account_id  = var.create_import_bucket ? local.account_id : coalesce(var.source_account_id, local.account_id)
  bucket_region      = var.create_import_bucket ? local.region : coalesce(var.source_region, local.region)
  export_bucket_name = var.create_import_bucket ? local.import_bucket_name : coalesce(var.export_bucket_name, "${coalesce(var.source_name_prefix, var.name_prefix)}-exports-${local.bucket_account_id}-${local.bucket_region}")
  export_bucket_arn  = "arn:${local.partition}:s3:::${local.export_bucket_name}"

  same_account_and_region = local.bucket_account_id == local.account_id && local.bucket_region == local.region

  mapping_table_name = "${var.name_prefix}-flow-mappings"
  mapping_s3_key     = "connect-flow-promotion/flow-mappings/${var.target_env}.json"

  in_vpc = length(var.vpc_subnet_ids) > 0
}
