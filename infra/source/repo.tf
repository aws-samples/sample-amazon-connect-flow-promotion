# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Optional AWS CodeCommit repository (enable_codecommit = true).
#
# The EXPORTER commits to it directly (codecommit_publisher.py, next to
# bitbucket_publisher.py): the repository layout is identical
# (contact-flows/, contact-flow-modules/, views/, manifest.json), so either
# Git target can feed a promotion pipeline, and both can be enabled together.
# S3 stays the system of record: a repository problem never fails an export.
# The exporter's IAM role (see iam.tf) is the only credential - no secrets.
# ---------------------------------------------------------------------------
locals {
  repo_name = coalesce(var.repo_name, "${var.name_prefix}-flows")
  repo_arn  = "arn:${local.partition}:codecommit:${local.region}:${local.account_id}:${local.repo_name}"
}

resource "aws_codecommit_repository" "flows" {
  #checkov:skip=CKV2_AWS_37:The exporter is the only writer; human review happens at the pipeline approval gate. Add an approval-rule template if people commit directly
  count = var.enable_codecommit && var.repo_create ? 1 : 0

  repository_name = local.repo_name
  description     = "Exported Amazon Connect flows, modules and views (${var.source_env}). Source of truth for promotion pipelines."
  kms_key_id      = var.kms_key_arn
}
