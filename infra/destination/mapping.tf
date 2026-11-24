# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Optional override-mapping store (MAPPING_STORAGE = dynamodb). The SSM store
# needs no infrastructure (paths are created on first write); the S3 store
# reuses the source stack's export bucket under connect-flow-promotion/flow-mappings/.
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "mappings" {
  count = var.mapping_storage == "dynamodb" ? 1 : 0

  name         = local.mapping_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "env"
  range_key    = "mapping_id"

  attribute {
    name = "env"
    type = "S"
  }

  attribute {
    name = "mapping_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = var.kms_key_arn
  }

  deletion_protection_enabled = var.deletion_protection
}
