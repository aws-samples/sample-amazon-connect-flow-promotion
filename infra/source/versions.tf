# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

terraform {
  required_version = ">= 1.6.0, < 2.0.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.70.0, < 6.0.0"
    }
  }

  # Remote state: copy backend.tf.example to backend.tf and run
  #   terraform init -backend-config=backend.hcl
  # Local state is used until then (fine for a throw-away test account).
}
