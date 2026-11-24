# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# kics-scan disable=ba2ed23b-52d3-45ca-be25-f6c358d45abd,ef0b316a-211e-42f1-888e-64efe172b755
# KICS false positives, verified by hand:
#   IAM policy allows for data exfiltration - every s3:GetObject statement in this file is scoped to named bucket ARNs/prefixes, never "*"; KICS cannot resolve the interpolated ARNs.
#   CloudWatch Without Retention Period Specified - retention_in_days is set from log_retention_days (default 365); KICS does not resolve variables.

# ---------------------------------------------------------------------------
# One promotion pipeline per target environment:
#
#   Source (CodeCommit) --> [Approve] --> Promote (CodeBuild: scripts/promote.py)
#
# Started by hand (or API) with PIPELINE VARIABLES that say what to promote:
#   RESOURCES             "Main IVR,Greeting module" | ALL      (required)
#   CHANGE_ID             ticket / change reference            (recorded by the importer)
#   DRY_RUN               "true" = print the plan only
#   INCLUDE_DEPENDENCIES  "true" = also ship what the selection references
# The variables are stored with every execution and shown on the approval step,
# so the pipeline history answers "who promoted which resources to which environment".
# There is no automatic trigger: nothing is promoted by a push.
# ---------------------------------------------------------------------------
locals {
  promote_script_b64 = base64gzip(file("${path.module}/../scripts/promote.py"))

  buildspec = <<-EOT
    version: 0.2
    phases:
      build:
        commands:
          - echo '${local.promote_script_b64}' | base64 -d | gunzip > /tmp/promote.py
          - python3 /tmp/promote.py
  EOT
}

resource "aws_cloudwatch_log_group" "promote" {
  for_each = local.envs

  name              = "/aws/codebuild/${var.name_prefix}-promote-${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
}

# ---- CodeBuild role: may assume ONLY this environment's promotion role ----
# The name must match the destination stack's trust pattern '<prefix>-<env>-promote-*'.
data "aws_iam_policy_document" "codebuild_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codebuild.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

data "aws_iam_policy_document" "codebuild" {
  for_each = local.envs

  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.promote[each.key].arn}:*"]
  }

  statement {
    sid       = "ReadPipelineArtifacts"
    actions   = ["s3:GetObject", "s3:GetObjectVersion"]
    resources = ["${aws_s3_bucket.artifacts.arn}/*"]
  }

  statement {
    sid       = "AssumeTargetPromotionRole"
    actions   = ["sts:AssumeRole"]
    resources = [each.value.promotion_role]
  }

  dynamic "statement" {
    for_each = local.use_kms ? [1] : []
    content {
      sid       = "UseCustomerManagedKey"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
      resources = [local.kms_key_arn]
    }
  }
}

resource "aws_iam_role" "codebuild" {
  for_each = local.envs

  name                 = "${each.value.dest_prefix}-${each.key}-promote-codebuild"
  assume_role_policy   = data.aws_iam_policy_document.codebuild_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

resource "aws_iam_role_policy" "codebuild" {
  for_each = local.envs

  name   = "promote"
  role   = aws_iam_role.codebuild[each.key].id
  policy = data.aws_iam_policy_document.codebuild[each.key].json
}

resource "aws_codebuild_project" "promote" {
  for_each = local.envs

  name           = "${var.name_prefix}-promote-${each.key}"
  description    = "Delivers the selected templates to ${each.key} and runs its importer."
  service_role   = aws_iam_role.codebuild[each.key].arn
  build_timeout  = 30
  encryption_key = local.kms_key_arn # null = AWS-managed key for CodeBuild

  source {
    type      = "CODEPIPELINE"
    buildspec = local.buildspec
  }

  artifacts {
    type = "CODEPIPELINE"
  }

  environment {
    compute_type = "BUILD_GENERAL1_SMALL"
    image        = "aws/codebuild/standard:7.0"
    type         = "LINUX_CONTAINER"

    environment_variable {
      name  = "SOURCE_ENV"
      value = var.source_env
    }
    environment_variable {
      name  = "TARGET_ENV"
      value = each.key
    }
    environment_variable {
      name  = "TARGET_REGION"
      value = each.value.region
    }
    environment_variable {
      name  = "PROMOTION_ROLE_ARN"
      value = each.value.promotion_role
    }
    environment_variable {
      name  = "IMPORT_BUCKET"
      value = each.value.import_bucket
    }
    environment_variable {
      name  = "EXPORT_PREFIX"
      value = each.value.export_prefix
    }
    environment_variable {
      name  = "IMPORTER_FUNCTION"
      value = each.value.importer_function
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.promote[each.key].name
    }
  }
}

# ---- CodePipeline role ----
data "aws_iam_policy_document" "pipeline_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codepipeline.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

data "aws_iam_policy_document" "pipeline" {
  for_each = local.envs

  statement {
    sid       = "Artifacts"
    actions   = ["s3:GetObject", "s3:GetObjectVersion", "s3:GetBucketVersioning", "s3:PutObject"]
    resources = [aws_s3_bucket.artifacts.arn, "${aws_s3_bucket.artifacts.arn}/*"]
  }

  statement {
    sid = "ReadRepository"
    actions = [
      "codecommit:GetBranch",
      "codecommit:GetCommit",
      "codecommit:UploadArchive",
      "codecommit:GetUploadArchiveStatus",
      "codecommit:CancelUploadArchive",
    ]
    resources = [local.repo_arn]
  }

  statement {
    sid       = "RunBuild"
    actions   = ["codebuild:BatchGetBuilds", "codebuild:StartBuild"]
    resources = [aws_codebuild_project.promote[each.key].arn]
  }

  dynamic "statement" {
    for_each = local.use_kms ? [1] : []
    content {
      sid       = "UseCustomerManagedKey"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
      resources = [local.kms_key_arn]
    }
  }

  dynamic "statement" {
    for_each = var.approval_notification_topic_arn != null ? [1] : []
    content {
      sid       = "NotifyApprovers"
      actions   = ["sns:Publish"]
      resources = [var.approval_notification_topic_arn]
    }
  }
}

resource "aws_iam_role" "pipeline" {
  for_each = local.envs

  name                 = "${var.name_prefix}-${each.key}-pipeline-role"
  assume_role_policy   = data.aws_iam_policy_document.pipeline_trust.json
  permissions_boundary = var.permissions_boundary_arn
}

resource "aws_iam_role_policy" "pipeline" {
  for_each = local.envs

  name   = "pipeline"
  role   = aws_iam_role.pipeline[each.key].id
  policy = data.aws_iam_policy_document.pipeline[each.key].json
}

resource "aws_codepipeline" "promote" {
  for_each = local.envs

  name           = "${var.name_prefix}-promote-${each.key}"
  role_arn       = aws_iam_role.pipeline[each.key].arn
  pipeline_type  = "V2"
  execution_mode = "QUEUED" # promotions to one environment run one after another, never dropped

  artifact_store {
    location = aws_s3_bucket.artifacts.bucket
    type     = "S3"

    dynamic "encryption_key" {
      for_each = local.use_kms ? [1] : []
      content {
        id   = local.kms_key_arn
        type = "KMS"
      }
    }
  }

  variable {
    name        = "RESOURCES"
    description = "Names (as shown in Connect) of the flows/modules/views to promote, comma separated, or ALL."
  }

  variable {
    name          = "CHANGE_ID"
    default_value = "n/a"
    description   = "Change / ticket reference, recorded by the importer and in the notification."
  }

  variable {
    name          = "DRY_RUN"
    default_value = "false"
    description   = "true = show what would be promoted, deliver nothing."
  }

  variable {
    name          = "INCLUDE_DEPENDENCIES"
    default_value = "false"
    description   = "true = also promote the modules/views/flows the selection references."
  }

  stage {
    name = "Source"
    action {
      name             = "Source"
      category         = "Source"
      owner            = "AWS"
      provider         = "CodeCommit"
      version          = "1"
      output_artifacts = ["source"]
      namespace        = "SourceVariables" # lets the approval show the exact commit
      configuration = {
        RepositoryName       = var.repository_name
        BranchName           = var.repository_branch
        PollForSourceChanges = "false" # no automatic trigger: promotions are always deliberate
        OutputArtifactFormat = "CODE_ZIP"
      }
    }
  }

  dynamic "stage" {
    for_each = each.value.require_approval ? [1] : []
    content {
      name = "Approve"
      action {
        name     = "Approve"
        category = "Approval"
        owner    = "AWS"
        provider = "Manual"
        version  = "1"
        configuration = merge(
          {
            CustomData = "Promote [#{variables.RESOURCES}] to ${each.key} (account ${each.value.account_id}, ${each.value.region})? Change: #{variables.CHANGE_ID}. Dry run: #{variables.DRY_RUN}. Revision: #{SourceVariables.CommitId}"
          },
          var.approval_notification_topic_arn != null ? { NotificationArn = var.approval_notification_topic_arn } : {},
        )
      }
    }
  }

  stage {
    name = "Promote"
    action {
      name            = "Promote"
      category        = "Build"
      owner           = "AWS"
      provider        = "CodeBuild"
      version         = "1"
      input_artifacts = ["source"]
      configuration = {
        ProjectName = aws_codebuild_project.promote[each.key].name
        EnvironmentVariables = jsonencode([
          { name = "RESOURCES", value = "#{variables.RESOURCES}", type = "PLAINTEXT" },
          { name = "CHANGE_ID", value = "#{variables.CHANGE_ID}", type = "PLAINTEXT" },
          { name = "DRY_RUN", value = "#{variables.DRY_RUN}", type = "PLAINTEXT" },
          { name = "INCLUDE_DEPENDENCIES", value = "#{variables.INCLUDE_DEPENDENCIES}", type = "PLAINTEXT" },
        ])
      }
    }
  }
}
