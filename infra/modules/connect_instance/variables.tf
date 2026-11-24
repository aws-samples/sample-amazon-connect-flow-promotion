# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

variable "instance_alias" {
  description = "Globally unique instance alias (becomes https://<alias>.my.connect.aws)."
  type        = string

  validation {
    condition     = can(regex("^[a-zA-Z0-9][a-zA-Z0-9-]{0,60}[a-zA-Z0-9]$", var.instance_alias))
    error_message = "instance_alias must be 2-62 alphanumeric/hyphen characters, not starting or ending with a hyphen."
  }
}

variable "identity_management_type" {
  description = "CONNECT_MANAGED, SAML or EXISTING_DIRECTORY."
  type        = string
}

variable "directory_id" {
  description = "Directory ID for EXISTING_DIRECTORY."
  type        = string
  default     = null
}

variable "inbound_calls_enabled" {
  description = "Enable inbound telephony."
  type        = bool
}

variable "outbound_calls_enabled" {
  description = "Enable outbound telephony."
  type        = bool
}

variable "tags" {
  description = "Tags for the instance."
  type        = map(string)
  default     = {}
}
