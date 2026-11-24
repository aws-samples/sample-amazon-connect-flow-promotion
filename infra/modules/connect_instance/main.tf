# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

terraform {
  required_providers {
    aws = {
      source = "hashicorp/aws"
    }
  }
}

# One Amazon Connect instance with the features the flow pipeline relies on.
# Flows, queues, prompts etc. are NOT managed here - they are what the
# exporter/importer move between instances.
resource "aws_connect_instance" "this" {
  instance_alias           = var.instance_alias
  identity_management_type = var.identity_management_type
  directory_id             = var.identity_management_type == "EXISTING_DIRECTORY" ? var.directory_id : null

  inbound_calls_enabled  = var.inbound_calls_enabled
  outbound_calls_enabled = var.outbound_calls_enabled

  contact_flow_logs_enabled        = true # flow execution logs in CloudWatch: essential when testing imported flows
  contact_lens_enabled             = false
  auto_resolve_best_voices_enabled = true
  early_media_enabled              = var.outbound_calls_enabled

  tags = var.tags

  lifecycle {
    precondition {
      condition     = var.identity_management_type != "EXISTING_DIRECTORY" || var.directory_id != null
      error_message = "directory_id is required when identity_management_type is EXISTING_DIRECTORY."
    }
  }
}
