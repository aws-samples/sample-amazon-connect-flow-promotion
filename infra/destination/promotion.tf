# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Promotion role: the ONLY way a pipeline reaches this environment.
#
# Assumable solely by the pipeline's CodeBuild role for this environment,
# matched by its exact ARN in each listed pipeline account. A name pattern
# would let anyone who can create a matching role in that account assume it.
# The principal is the account root narrowed by aws:PrincipalArn, so the role
# need not exist yet. sts:SetSourceIdentity lets the pipeline stamp every
# session with who started it (CloudTrail keeps it across the session).
# The role can write templates (and plans) into the import bucket and invoke
# the importer - it cannot touch Connect, read anything back, or do anything
# else. The source environment gets no access.
# ---------------------------------------------------------------------------
locals {
  promotion_role_name = "${var.name_prefix}-${var.target_env}-promotion"
  pipeline_accounts   = toset(var.pipeline_account_ids)
  pipeline_role_name  = coalesce(var.pipeline_role_name, "${var.name_prefix}-${var.target_env}-promote-codebuild")
  pipeline_role_arns  = { for a in local.pipeline_accounts : a => "arn:${local.partition}:iam::${a}:role/${local.pipeline_role_name}" }
}

data "aws_iam_policy_document" "promotion_trust" {
  count = length(local.pipeline_accounts) > 0 ? 1 : 0

  dynamic "statement" {
    for_each = local.pipeline_accounts
    content {
      sid     = "Pipeline${statement.value}"
      actions = ["sts:AssumeRole", "sts:SetSourceIdentity"]
      principals {
        type        = "AWS"
        identifiers = ["arn:${local.partition}:iam::${statement.value}:root"]
      }
      condition {
        test     = "StringEquals"
        variable = "aws:PrincipalArn"
        values   = [local.pipeline_role_arns[statement.value]]
      }
    }
  }
}

data "aws_iam_policy_document" "promotion" {
  count = length(local.pipeline_accounts) > 0 ? 1 : 0

  statement {
    sid       = "ListImportBucket"
    actions   = ["s3:ListBucket"]
    resources = [local.export_bucket_arn]
  }

  # Templates for an apply, and the Plan stage's deliveries under plans/
  # (read by the importer in plan mode, expired by the bucket lifecycle).
  statement {
    sid     = "DeliverTemplates"
    actions = ["s3:PutObject"]
    resources = [
      "${local.export_bucket_arn}/${var.export_prefix}/*",
      "${local.export_bucket_arn}/${local.plan_prefix}/*",
    ]
  }

  statement {
    sid       = "RunImporter"
    actions   = ["lambda:InvokeFunction"]
    resources = [module.importer.function_arn]
  }
}

resource "aws_iam_role" "promotion" {
  count = length(local.pipeline_accounts) > 0 ? 1 : 0

  name                 = local.promotion_role_name
  description          = "Lets the ${var.target_env} promotion pipeline deliver templates and run the importer."
  assume_role_policy   = data.aws_iam_policy_document.promotion_trust[0].json
  permissions_boundary = var.permissions_boundary_arn
  max_session_duration = 3600
}

resource "aws_iam_role_policy" "promotion" {
  count = length(local.pipeline_accounts) > 0 ? 1 : 0

  name   = "promotion"
  role   = aws_iam_role.promotion[0].id
  policy = data.aws_iam_policy_document.promotion[0].json
}
