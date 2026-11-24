# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Bitbucket credentials (exporter). Created WITHOUT a value: the secret value
# ({"username": "...", "password": "<HTTP access token>"}) is put out-of-band
# so no credential ever lands in Terraform state or code.
# ---------------------------------------------------------------------------
resource "aws_secretsmanager_secret" "bitbucket" {
  #checkov:skip=CKV2_AWS_57:The value is an externally issued Git access token; rotate it at the Git server and update the secret out-of-band
  count = var.bitbucket.enabled && var.bitbucket.create_secret ? 1 : 0

  name        = local.bitbucket_secret_name
  description = "Bitbucket HTTP access token for the contact flow exporter (value set out-of-band)."
  kms_key_id  = var.kms_key_arn
}

data "aws_secretsmanager_secret" "bitbucket" {
  count = var.bitbucket.enabled && !var.bitbucket.create_secret ? 1 : 0
  name  = local.bitbucket_secret_name
}
