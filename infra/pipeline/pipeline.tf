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
#   Source (CodeCommit) --> Plan --> [Approve] --> Promote
#
# Plan and Promote run the same CodeBuild project (scripts/promote.py) with
# PROMOTE_MODE plan / apply. Plan delivers the selection under plans/<execution>/
# in the target, runs the importer read-only and hands its summary and build
# URL to the approval, so approvers see what will change before anything does.
#
# Started by hand (or API) with PIPELINE VARIABLES that say what to promote:
#   RESOURCES             "Main IVR,Greeting module" | ALL | none
#   RELEASE               release manifest releases/<RELEASE>.json | none
#                         (exactly one of RESOURCES / RELEASE)
#   CHANGE_ID             ticket / change reference            (recorded by the importer)
#   DRY_RUN               "true" = list the selection only; the target is not contacted
#   INCLUDE_DEPENDENCIES  "true" = also ship what the selection references
#   ATOMIC                "true" = roll back the whole run when anything fails
# Pin an execution to the commit another environment got with
#   --source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<sha>
# The variables are stored with every execution and shown on the approval step,
# and every successful promotion is recorded in the promotions table, so the
# history answers "who promoted which templates to which environment".
# There is no automatic trigger: nothing is promoted by a push.
# ---------------------------------------------------------------------------
locals {
  promote_script_b64  = base64gzip(file("${path.module}/../scripts/promote.py"))
  template_module_b64 = base64gzip(file("${path.module}/../../lambdas/shared/connect_template.py"))
  # Headroom below what CodeBuild accepts for an inline buildspec; checked at plan time.
  buildspec_max_length = 20000

  # Both files are embedded in the project, never read from the checkout: the export
  # repository's content can never change the promotion logic. The plan's summary
  # reaches the approval as exported variables (PlanVariables namespace).
  buildspec = <<-EOT
    version: 0.2
    env:
      variables:
        PLAN_VARIABLES_DIR: /tmp/plan-variables
      exported-variables:
        - PLAN_SUMMARY
        - PLAN_URL
    phases:
      build:
        commands:
          - mkdir -p /tmp/promote
          - echo '${local.template_module_b64}' | base64 -d | gunzip > /tmp/promote/connect_template.py
          - echo '${local.promote_script_b64}' | base64 -d | gunzip > /tmp/promote/promote.py
          - python3 /tmp/promote/promote.py
          - export PLAN_SUMMARY="$(cat "$PLAN_VARIABLES_DIR/PLAN_SUMMARY" 2>/dev/null || echo -)"
          - export PLAN_URL="$CODEBUILD_BUILD_URL"
  EOT

  # What every promote.py run receives from the pipeline (action-level variables).
  build_variables = [
    { name = "RESOURCES", value = "#{variables.RESOURCES}", type = "PLAINTEXT" },
    { name = "RELEASE", value = "#{variables.RELEASE}", type = "PLAINTEXT" },
    { name = "CHANGE_ID", value = "#{variables.CHANGE_ID}", type = "PLAINTEXT" },
    { name = "DRY_RUN", value = "#{variables.DRY_RUN}", type = "PLAINTEXT" },
    { name = "INCLUDE_DEPENDENCIES", value = "#{variables.INCLUDE_DEPENDENCIES}", type = "PLAINTEXT" },
    { name = "PIPELINE_EXECUTION_ID", value = "#{codepipeline.PipelineExecutionId}", type = "PLAINTEXT" },
    { name = "COMMIT_ID", value = "#{SourceVariables.CommitId}", type = "PLAINTEXT" },
  ]
  plan_action_variables = jsonencode(concat(local.build_variables, [
    { name = "PROMOTE_MODE", value = "plan", type = "PLAINTEXT" },
  ]))
  promote_action_variables = jsonencode(concat(local.build_variables, [
    { name = "PROMOTE_MODE", value = "apply", type = "PLAINTEXT" },
    { name = "ATOMIC", value = "#{variables.ATOMIC}", type = "PLAINTEXT" },
  ]))
}

resource "aws_cloudwatch_log_group" "promote" {
  for_each = local.envs

  name              = "/aws/codebuild/${var.name_prefix}-promote-${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = local.kms_key_arn
}

# ---- CodeBuild role: may assume ONLY this environment's promotion role ----
# The name '<prefix>-<env>-promote-codebuild' is pinned by the destination stack's
# promotion role trust policy (aws:PrincipalArn); do not change it.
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

  # SetSourceIdentity: the session names the pipeline execution in the target's CloudTrail.
  statement {
    sid       = "AssumeTargetPromotionRole"
    actions   = ["sts:AssumeRole", "sts:SetSourceIdentity"]
    resources = [each.value.promotion_role]
  }

  # Records only this environment's promotions (partition key = this environment).
  statement {
    sid       = "RecordPromotions"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.promotions.arn]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = [each.key]
    }
  }

  # Order gate: reads only the promote_after environment's promotions.
  dynamic "statement" {
    for_each = each.value.promote_after != null ? [each.value.promote_after] : []
    content {
      sid       = "ReadOrderGate"
      actions   = ["dynamodb:GetItem"]
      resources = [aws_dynamodb_table.promotions.arn]
      condition {
        test     = "ForAllValues:StringEquals"
        variable = "dynamodb:LeadingKeys"
        values   = [statement.value]
      }
    }
  }

  # Who approved this execution (recorded with the promotion, checked for require_distinct_approver).
  dynamic "statement" {
    for_each = each.value.require_approval ? [1] : []
    content {
      sid       = "ReadApproval"
      actions   = ["codepipeline:ListActionExecutions"]
      resources = [each.value.pipeline_arn]
    }
  }

  # Who started this execution (require_distinct_approver).
  dynamic "statement" {
    for_each = each.value.require_distinct_approver ? [1] : []
    content {
      sid       = "ReadExecutionStarter"
      actions   = ["codepipeline:GetPipelineExecution"]
      resources = [each.value.pipeline_arn]
    }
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

  name         = "${var.name_prefix}-promote-${each.key}"
  description  = "Plans and delivers the selected templates to ${each.key} and runs its importer."
  service_role = aws_iam_role.codebuild[each.key].arn
  # One importer run takes up to 15 minutes; ATOMIC=false continues pending resources for up to
  # five more runs, and a busy importer is waited for (throttling retries).
  build_timeout  = 120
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
    environment_variable {
      name  = "PROMOTIONS_TABLE"
      value = aws_dynamodb_table.promotions.name
    }
    environment_variable {
      name  = "PIPELINE_NAME"
      value = each.value.pipeline_name
    }
    environment_variable {
      name  = "REQUIRE_APPROVAL"
      value = tostring(each.value.require_approval)
    }
    environment_variable {
      name  = "REQUIRE_DISTINCT_APPROVER"
      value = tostring(each.value.require_distinct_approver)
    }
    environment_variable {
      name  = "ALLOW_UNPUBLISHED"
      value = tostring(each.value.allow_unpublished)
    }
    dynamic "environment_variable" {
      for_each = each.value.promote_after != null ? [each.value.promote_after] : []
      content {
        name  = "PROMOTE_AFTER"
        value = environment_variable.value
      }
    }
  }

  logs_config {
    cloudwatch_logs {
      group_name = aws_cloudwatch_log_group.promote[each.key].name
    }
  }

  lifecycle {
    precondition {
      condition     = length(local.buildspec) <= local.buildspec_max_length
      error_message = "The inline buildspec is ${length(local.buildspec)} characters (limit ${local.buildspec_max_length}): shrink promote.py / connect_template.py or deliver them as an S3 object whose sha256 the buildspec verifies."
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

  name           = each.value.pipeline_name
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

  # Descriptions are limited to 200 characters by CodePipeline.
  variable {
    name          = "RESOURCES"
    default_value = "none"
    description   = "Names (as shown in Connect) of the flows/modules/views to promote, comma separated, or ALL. none = use RELEASE."
  }

  variable {
    name          = "RELEASE"
    default_value = "none"
    description   = "Release manifest releases/<RELEASE>.json. none = use RESOURCES. Pin the commit: --source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<sha>"
  }

  variable {
    name          = "CHANGE_ID"
    default_value = "n/a"
    description   = "Change / ticket reference, recorded by the importer and in the notification (default: the release's change_id)."
  }

  variable {
    name          = "DRY_RUN"
    default_value = "false"
    description   = "true = list the selection only; the target is not contacted and nothing is delivered."
  }

  variable {
    name          = "INCLUDE_DEPENDENCIES"
    default_value = "false"
    description   = "true = also promote the modules/views/flows the selection references (a release manifest's setting wins)."
  }

  variable {
    name          = "ATOMIC"
    default_value = "true"
    description   = "true = any failure rolls back every change of the run. false = keep what succeeded and continue resources the importer left pending."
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

  # Read-only: the importer plans against the live target; nothing is changed there.
  stage {
    name = "Plan"
    action {
      name            = "Plan"
      category        = "Build"
      owner           = "AWS"
      provider        = "CodeBuild"
      version         = "1"
      input_artifacts = ["source"]
      namespace       = "PlanVariables" # PLAN_SUMMARY and PLAN_URL for the approval
      configuration = {
        ProjectName          = aws_codebuild_project.promote[each.key].name
        EnvironmentVariables = local.plan_action_variables
      }
    }
  }

  dynamic "stage" {
    for_each = each.value.require_approval ? [1] : []
    content {
      name = "Approve" # stage and action name are part of the approver policy's action ARN
      action {
        name     = "Approve"
        category = "Approval"
        owner    = "AWS"
        provider = "Manual"
        version  = "1"
        configuration = merge(
          {
            CustomData         = "Promote to ${each.key} (account ${each.value.account_id}, ${each.value.region}) at commit #{SourceVariables.CommitId}, atomic #{variables.ATOMIC}. Plan: #{PlanVariables.PLAN_SUMMARY}"
            ExternalEntityLink = "#{PlanVariables.PLAN_URL}"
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
        ProjectName          = aws_codebuild_project.promote[each.key].name
        EnvironmentVariables = local.promote_action_variables
      }
    }
  }
}
