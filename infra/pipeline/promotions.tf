# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# ---------------------------------------------------------------------------
# Promotion record and approval governance.
#
# Promotions table: one item per (environment, resource) = the template last
# promoted there successfully (sha256 of the Git document, commit, change,
# execution, approver, time). An environment with promote_after reads the
# other environment's items before anything is delivered (the order gate).
# Each build role may write only its own environment's items and read only
# its promote_after environment's items (dynamodb:LeadingKeys).
#
# Approver policy: attach it to the people / roles who approve promotions to
# that environment. It allows the approval of that one pipeline's Approve
# action, plus reading the pipeline and the Plan build log the approval links to.
# ---------------------------------------------------------------------------
resource "aws_dynamodb_table" "promotions" {
  name         = "${var.name_prefix}-promotions"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "environment"
  range_key    = "resource" # <resource_type>#<resource name>

  attribute {
    name = "environment"
    type = "S"
  }

  attribute {
    name = "resource"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = local.kms_key_arn # null = AWS-managed key (aws/dynamodb)
  }

  deletion_protection_enabled = var.deletion_protection
}

data "aws_iam_policy_document" "approver" {
  for_each = { for key, e in local.envs : key => e if e.require_approval }

  statement {
    sid = "ViewPipeline"
    actions = [
      "codepipeline:GetPipeline",
      "codepipeline:GetPipelineState",
      "codepipeline:GetPipelineExecution",
      "codepipeline:ListPipelineExecutions",
      "codepipeline:ListActionExecutions",
    ]
    resources = [each.value.pipeline_arn]
  }

  statement {
    sid       = "ApproveOrReject"
    actions   = ["codepipeline:PutApprovalResult"]
    resources = [each.value.approval_action_arn]
  }

  statement {
    sid       = "ReadPlanBuild"
    actions   = ["codebuild:BatchGetBuilds"]
    resources = [aws_codebuild_project.promote[each.key].arn]
  }

  statement {
    sid       = "ReadPlanLog"
    actions   = ["logs:GetLogEvents"]
    resources = ["${aws_cloudwatch_log_group.promote[each.key].arn}:log-stream:*"]
  }
}

resource "aws_iam_policy" "approver" {
  for_each = data.aws_iam_policy_document.approver

  name        = "${var.name_prefix}-${each.key}-promotion-approver"
  description = "Approve or reject promotions to ${each.key} (pipeline ${local.envs[each.key].pipeline_name}) and read their plan."
  policy      = each.value.json
}
