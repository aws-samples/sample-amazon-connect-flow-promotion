# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Amazon Connect SOURCE instance (the exporter reads it). The alias is
# globally unique, so it is derived from name_prefix + env + an optional
# suffix - never hardcoded.
# ---------------------------------------------------------------------------
module "connect_source" {
  source = "../modules/connect_instance"
  count  = var.create_connect_instance ? 1 : 0

  instance_alias           = "${var.name_prefix}-${var.source_env}${local.alias_suffix}"
  identity_management_type = var.connect_identity_management_type
  directory_id             = var.connect_directory_id
  inbound_calls_enabled    = var.connect_inbound_calls_enabled
  outbound_calls_enabled   = var.connect_outbound_calls_enabled
  tags                     = { Role = "source" }
}

# Fail at plan time (not at Lambda runtime) when an existing instance is expected but missing.
resource "terraform_data" "instance_inputs" {
  lifecycle {
    precondition {
      condition     = var.create_connect_instance || var.source_connect_instance_id != null
      error_message = "Set source_connect_instance_id when create_connect_instance = false."
    }
  }
}
