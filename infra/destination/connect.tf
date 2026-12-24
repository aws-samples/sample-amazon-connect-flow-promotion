# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Amazon Connect TARGET instance (the importer writes it). The alias is
# globally unique, so it is derived from name_prefix + env + an optional
# suffix - never hardcoded.
# ---------------------------------------------------------------------------
module "connect_target" {
  source = "../modules/connect_instance"
  count  = var.create_connect_instance ? 1 : 0

  instance_alias           = "${var.name_prefix}-${var.target_env}${local.alias_suffix}"
  identity_management_type = var.connect_identity_management_type
  directory_id             = var.connect_directory_id
  inbound_calls_enabled    = var.connect_inbound_calls_enabled
  outbound_calls_enabled   = var.connect_outbound_calls_enabled
  tags                     = { Role = "target" }
}

# Fail at plan time (not at Lambda runtime) on inputs that cannot work.
resource "terraform_data" "instance_inputs" {
  lifecycle {
    precondition {
      condition     = var.create_connect_instance || var.target_connect_instance_id != null
      error_message = "Set target_connect_instance_id when create_connect_instance = false."
    }
    precondition {
      condition     = var.source_env != var.target_env
      error_message = "source_env and target_env must differ."
    }
    precondition {
      condition     = var.source_connect_instance_id == null || var.source_connect_instance_id != local.target_instance_id
      error_message = "Source and target Connect instances must differ - importing into the exported instance would loop."
    }
    precondition {
      condition     = !var.enable_s3_import_trigger || local.same_account_and_region
      error_message = "enable_s3_import_trigger needs the export bucket in this account and region (S3 cannot invoke a Lambda elsewhere). Use import_schedule_expression, or invoke the importer manually."
    }
    # A pipeline environment imports only what the pipeline approved: an S3 or
    # scheduled import would bypass the approval, and with reserved
    # concurrency 1 it would also throttle the pipeline's synchronous invoke.
    precondition {
      condition     = length(var.pipeline_account_ids) == 0 || (!var.enable_s3_import_trigger && var.import_schedule_expression == null)
      error_message = "With pipeline_account_ids set, enable_s3_import_trigger must be false and import_schedule_expression null: auto-imports would bypass the pipeline's approval and throttle its synchronous importer invoke (reserved concurrency 1)."
    }
  }
}
