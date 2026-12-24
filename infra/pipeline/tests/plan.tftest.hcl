# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# PIPELINE stack offline tests: mocked provider, no credentials, nothing created.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::mock-bucket" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::123456789012:policy/mock" }
  }
  mock_resource "aws_codebuild_project" {
    defaults = { arn = "arn:aws:codebuild:us-east-1:123456789012:project/mock" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:mock" }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = { arn = "arn:aws:dynamodb:us-east-1:123456789012:table/connect-flows-promotions" }
  }
}

variables {
  aws_region          = "us-east-1"
  name_prefix         = "connect-flows"
  source_env          = "dev01"
  repository_name     = "connect-flows-flows"
  allowed_account_ids = []
  environments = {
    test01 = { account_id = "123456789013", region = "us-east-1", require_approval = false }
    prod   = { account_id = "123456789014", region = "us-west-2", promote_after = "test01", require_distinct_approver = true }
  }
}

run "one_pipeline_per_environment_with_derived_names" {
  command = apply # mocked provider: nothing is created

  assert {
    condition     = length(aws_codepipeline.promote) == 2 && aws_codepipeline.promote["prod"].name == "connect-flows-promote-prod"
    error_message = "one pipeline per environment, named from name_prefix + env"
  }

  assert {
    condition     = local.envs["prod"].promotion_role == "arn:aws:iam::123456789014:role/connect-flows-prod-promotion" && local.envs["prod"].import_bucket == "connect-flows-imports-123456789014-us-west-2" && local.envs["prod"].importer_function == "connect-flows-prod-flow-importer"
    error_message = "per-environment defaults must follow the destination stack's naming"
  }
}

run "plan_runs_before_the_optional_approval" {
  command = apply

  assert {
    condition     = [for s in aws_codepipeline.promote["prod"].stage : s.name] == ["Source", "Plan", "Approve", "Promote"]
    error_message = "prod: Source, Plan, Approve, Promote (approval is on by default)"
  }

  assert {
    condition     = [for s in aws_codepipeline.promote["test01"].stage : s.name] == ["Source", "Plan", "Promote"]
    error_message = "test01 (require_approval = false): Source, Plan, Promote"
  }
}

run "plan_and_promote_run_the_same_project_in_their_own_mode" {
  command = apply

  assert {
    condition     = aws_codepipeline.promote["prod"].stage[1].action[0].namespace == "PlanVariables" && aws_codepipeline.promote["prod"].stage[1].action[0].configuration["ProjectName"] == aws_codepipeline.promote["prod"].stage[3].action[0].configuration["ProjectName"]
    error_message = "Plan exports its variables in namespace PlanVariables and uses the Promote project"
  }

  assert {
    condition     = contains(jsondecode(aws_codepipeline.promote["prod"].stage[1].action[0].configuration["EnvironmentVariables"]), { name = "PROMOTE_MODE", value = "plan", type = "PLAINTEXT" }) && !contains([for v in jsondecode(aws_codepipeline.promote["prod"].stage[1].action[0].configuration["EnvironmentVariables"]) : v.name], "ATOMIC")
    error_message = "the Plan action runs promote.py with PROMOTE_MODE=plan"
  }

  assert {
    condition     = contains(jsondecode(aws_codepipeline.promote["prod"].stage[3].action[0].configuration["EnvironmentVariables"]), { name = "PROMOTE_MODE", value = "apply", type = "PLAINTEXT" }) && contains(jsondecode(aws_codepipeline.promote["prod"].stage[3].action[0].configuration["EnvironmentVariables"]), { name = "ATOMIC", value = "#{variables.ATOMIC}", type = "PLAINTEXT" })
    error_message = "the Promote action runs promote.py with PROMOTE_MODE=apply and the ATOMIC variable"
  }

  assert {
    condition = alltrue([for i in [1, 3] : alltrue([
      contains(jsondecode(aws_codepipeline.promote["prod"].stage[i].action[0].configuration["EnvironmentVariables"]), { name = "PIPELINE_EXECUTION_ID", value = "#{codepipeline.PipelineExecutionId}", type = "PLAINTEXT" }),
      contains(jsondecode(aws_codepipeline.promote["prod"].stage[i].action[0].configuration["EnvironmentVariables"]), { name = "RELEASE", value = "#{variables.RELEASE}", type = "PLAINTEXT" }),
      contains(jsondecode(aws_codepipeline.promote["prod"].stage[i].action[0].configuration["EnvironmentVariables"]), { name = "COMMIT_ID", value = "#{SourceVariables.CommitId}", type = "PLAINTEXT" }),
    ])])
    error_message = "both actions get the execution ID (plan prefix, approver checks, audit), RELEASE and the commit"
  }
}

run "approval_shows_the_plan" {
  command = apply

  assert {
    condition     = strcontains(aws_codepipeline.promote["prod"].stage[2].action[0].configuration["CustomData"], "#{PlanVariables.PLAN_SUMMARY}") && strcontains(aws_codepipeline.promote["prod"].stage[2].action[0].configuration["CustomData"], "#{SourceVariables.CommitId}")
    error_message = "the approval comment must show the plan summary and the commit"
  }

  assert {
    condition     = aws_codepipeline.promote["prod"].stage[2].action[0].configuration["ExternalEntityLink"] == "#{PlanVariables.PLAN_URL}"
    error_message = "the approval must link to the plan build"
  }

  assert {
    condition     = length(aws_codepipeline.promote["prod"].stage[2].action[0].configuration["CustomData"]) <= 200
    error_message = "the fixed part of the approval comment must leave room for the 300-character plan summary"
  }
}

run "no_automatic_trigger_and_selection_variables" {
  command = apply

  assert {
    condition     = [for a in aws_codepipeline.promote["prod"].stage[0].action : a.configuration["PollForSourceChanges"]] == ["false"]
    error_message = "promotions must never start from a push"
  }

  assert {
    condition     = toset([for v in aws_codepipeline.promote["prod"].variable : v.name]) == toset(["RESOURCES", "RELEASE", "CHANGE_ID", "DRY_RUN", "INCLUDE_DEPENDENCIES", "ATOMIC"])
    error_message = "pipeline variables select what is promoted"
  }

  assert {
    condition     = { for v in aws_codepipeline.promote["prod"].variable : v.name => v.default_value if contains(["RESOURCES", "RELEASE", "ATOMIC", "DRY_RUN"], v.name) } == { RESOURCES = "none", RELEASE = "none", ATOMIC = "true", DRY_RUN = "false" }
    error_message = "RESOURCES and RELEASE default to none (promote.py refuses to run unless exactly one is given); ATOMIC defaults to true"
  }

  assert {
    condition     = alltrue([for v in aws_codepipeline.promote["prod"].variable : length(v.description) <= 200])
    error_message = "CodePipeline limits variable descriptions to 200 characters"
  }
}

run "buildspec_embeds_the_promotion_logic" {
  command = apply

  assert {
    condition     = strcontains(local.buildspec, base64gzip(file("../scripts/promote.py"))) && strcontains(local.buildspec, base64gzip(file("../../lambdas/shared/connect_template.py")))
    error_message = "promote.py and connect_template.py must both be embedded (never read from the export repository)"
  }

  assert {
    condition     = strcontains(local.buildspec, "exported-variables:") && strcontains(local.buildspec, "- PLAN_SUMMARY") && strcontains(local.buildspec, "- PLAN_URL")
    error_message = "the buildspec must export PLAN_SUMMARY and PLAN_URL for the approval"
  }

  assert {
    condition     = length(local.buildspec) <= 20000 && aws_codebuild_project.promote["prod"].source[0].buildspec == local.buildspec
    error_message = "the inline buildspec must stay under 20,000 characters"
  }
}

run "promotions_table_records_each_environment" {
  command = apply

  assert {
    condition     = aws_dynamodb_table.promotions.name == "connect-flows-promotions" && aws_dynamodb_table.promotions.hash_key == "environment" && aws_dynamodb_table.promotions.range_key == "resource"
    error_message = "promotions table: pk environment, sk resource"
  }

  assert {
    condition     = aws_dynamodb_table.promotions.point_in_time_recovery[0].enabled && aws_dynamodb_table.promotions.deletion_protection_enabled && aws_dynamodb_table.promotions.server_side_encryption[0].kms_key_arn == aws_kms_key.pipeline[0].arn
    error_message = "promotions table: PITR, deletion protection and the stack's KMS key"
  }

  assert {
    condition     = toset([for v in aws_codebuild_project.promote["prod"].environment[0].environment_variable : "${v.name}=${v.value}" if contains(["PROMOTIONS_TABLE", "PROMOTE_AFTER", "REQUIRE_DISTINCT_APPROVER", "ALLOW_UNPUBLISHED", "PIPELINE_NAME", "REQUIRE_APPROVAL"], v.name)]) == toset(["PROMOTIONS_TABLE=connect-flows-promotions", "PROMOTE_AFTER=test01", "REQUIRE_DISTINCT_APPROVER=true", "ALLOW_UNPUBLISHED=false", "PIPELINE_NAME=connect-flows-promote-prod", "REQUIRE_APPROVAL=true"])
    error_message = "prod's build gets the table, its order gate, the approver rule and the unpublished rule from Terraform"
  }

  assert {
    condition     = !contains([for v in aws_codebuild_project.promote["test01"].environment[0].environment_variable : v.name], "PROMOTE_AFTER")
    error_message = "no order gate where promote_after is not set"
  }
}

run "build_role_is_least_privilege" {
  command = apply

  assert {
    condition     = one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "AssumeTargetPromotionRole"]).actions == toset(["sts:AssumeRole", "sts:SetSourceIdentity"]) && one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "AssumeTargetPromotionRole"]).resources == toset(["arn:aws:iam::123456789014:role/connect-flows-prod-promotion"])
    error_message = "the build role may assume (with a source identity) only its environment's promotion role"
  }

  assert {
    condition     = toset(one(one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s.condition if s.sid == "RecordPromotions"])).values) == toset(["prod"]) && one(one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s.condition if s.sid == "RecordPromotions"])).variable == "dynamodb:LeadingKeys" && one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "RecordPromotions"]).actions == toset(["dynamodb:PutItem"]) && one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "RecordPromotions"]).resources == toset([aws_dynamodb_table.promotions.arn])
    error_message = "the build role may record only its own environment's promotions, in the exact table"
  }

  assert {
    condition     = toset(one(one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s.condition if s.sid == "ReadOrderGate"])).values) == toset(["test01"]) && length([for s in data.aws_iam_policy_document.codebuild["test01"].statement : s if s.sid == "ReadOrderGate"]) == 0
    error_message = "only an environment with promote_after reads promotions, and only that environment's"
  }

  assert {
    condition     = one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "ReadExecutionStarter"]).resources == toset(["arn:aws:codepipeline:us-east-1:123456789012:connect-flows-promote-prod"]) && one([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "ReadApproval"]).actions == toset(["codepipeline:ListActionExecutions"])
    error_message = "the approver checks read only this environment's pipeline"
  }

  assert {
    condition     = length([for s in data.aws_iam_policy_document.codebuild["test01"].statement : s if contains(["ReadApproval", "ReadExecutionStarter"], s.sid)]) == 0
    error_message = "no pipeline read access without an Approve stage"
  }
}

run "approver_policy_per_environment_with_an_approval" {
  command = apply

  assert {
    condition     = keys(aws_iam_policy.approver) == ["prod"] && aws_iam_policy.approver["prod"].name == "connect-flows-prod-promotion-approver" && output.approver_policy_arns["prod"] == aws_iam_policy.approver["prod"].arn
    error_message = "one approver policy (output by ARN) per environment that has an Approve stage"
  }

  assert {
    condition     = one([for s in data.aws_iam_policy_document.approver["prod"].statement : s if s.sid == "ApproveOrReject"]).actions == toset(["codepipeline:PutApprovalResult"]) && one([for s in data.aws_iam_policy_document.approver["prod"].statement : s if s.sid == "ApproveOrReject"]).resources == toset(["arn:aws:codepipeline:us-east-1:123456789012:connect-flows-promote-prod/Approve/Approve"])
    error_message = "approvers may approve only this pipeline's Approve action"
  }

  assert {
    condition     = alltrue([for s in data.aws_iam_policy_document.approver["prod"].statement : s.sid == "ApproveOrReject" || alltrue([for a in s.actions : can(regex("^(codepipeline:(Get|List)|codebuild:BatchGet|logs:Get)", a))])])
    error_message = "everything else in the approver policy is read-only"
  }
}

run "build_role_name_matches_the_destination_trust" {
  command = apply

  assert {
    condition     = aws_iam_role.codebuild["prod"].name == "connect-flows-prod-promote-codebuild"
    error_message = "the destination's promotion role trust pins '<prefix>-<env>-promote-codebuild'"
  }
}

run "environment_can_use_a_different_destination_prefix" {
  command = plan

  variables {
    environments = {
      staging = { account_id = "123456789013", region = "us-east-1", name_prefix = "acme" }
    }
  }

  assert {
    condition     = aws_iam_role.codebuild["staging"].name == "acme-staging-promote-codebuild" && local.envs["staging"].promotion_role == "arn:aws:iam::123456789013:role/acme-staging-promotion"
    error_message = "a different destination name_prefix must flow into the role names"
  }
}

run "bad_account_id_rejected" {
  command = plan

  variables {
    environments = { staging = { account_id = "abc", region = "us-east-1" } }
  }

  expect_failures = [var.environments]
}

run "promote_after_must_name_another_environment" {
  command = plan

  variables {
    environments = {
      prod = { account_id = "123456789014", region = "us-east-1", promote_after = "staging" }
    }
  }

  expect_failures = [var.environments]
}

run "promote_after_cannot_name_itself" {
  command = plan

  variables {
    environments = {
      prod = { account_id = "123456789014", region = "us-east-1", promote_after = "prod" }
    }
  }

  expect_failures = [var.environments]
}

run "distinct_approver_needs_an_approval" {
  command = plan

  variables {
    environments = {
      prod = { account_id = "123456789014", region = "us-east-1", require_approval = false, require_distinct_approver = true }
    }
  }

  expect_failures = [var.environments]
}

run "creates_a_rotating_key_by_default" {
  command = apply

  assert {
    condition     = length(aws_kms_key.pipeline) == 1 && aws_kms_key.pipeline[0].enable_key_rotation
    error_message = "without kms_key_arn the stack must create a customer-managed key with rotation"
  }

  assert {
    condition     = aws_cloudwatch_log_group.promote["prod"].kms_key_id == aws_kms_key.pipeline[0].arn && aws_codebuild_project.promote["prod"].encryption_key == aws_kms_key.pipeline[0].arn && one(one(aws_codepipeline.promote["prod"].artifact_store).encryption_key).id == aws_kms_key.pipeline[0].arn
    error_message = "build logs, CodeBuild and the artifact store must use the created key"
  }
}

run "aws_managed_keys_when_opted_out" {
  command = apply

  variables {
    create_kms_key = false
  }

  assert {
    # (CodeBuild's encryption_key is computed, so the mocked provider fills it in; not asserted here.)
    condition     = length(aws_kms_key.pipeline) == 0 && aws_cloudwatch_log_group.promote["prod"].kms_key_id == null && length(one(aws_codepipeline.promote["prod"].artifact_store).encryption_key) == 0 && one(one(aws_s3_bucket_server_side_encryption_configuration.artifacts.rule).apply_server_side_encryption_by_default).sse_algorithm == "AES256"
    error_message = "create_kms_key = false must fall back to AWS-managed keys and SSE-S3"
  }

  assert {
    # (The table's kms_key_arn is computed, so the mocked provider fills it in; not asserted here.)
    condition     = length([for s in data.aws_iam_policy_document.codebuild["prod"].statement : s if s.sid == "UseCustomerManagedKey"]) == 0
    error_message = "without a customer-managed key the build role gets no KMS grant"
  }
}

run "customer_managed_key_is_used_everywhere" {
  command = apply

  variables {
    kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition     = aws_cloudwatch_log_group.promote["prod"].kms_key_id == var.kms_key_arn && aws_codebuild_project.promote["prod"].encryption_key == var.kms_key_arn && aws_dynamodb_table.promotions.server_side_encryption[0].kms_key_arn == var.kms_key_arn
    error_message = "build logs, the CodeBuild project and the promotions table must use the customer-managed key"
  }

  assert {
    condition     = one(one(aws_codepipeline.promote["prod"].artifact_store).encryption_key).id == var.kms_key_arn
    error_message = "the artifact store must use the customer-managed key"
  }

  assert {
    condition     = one(one(aws_s3_bucket_server_side_encryption_configuration.artifacts.rule).apply_server_side_encryption_by_default).sse_algorithm == "aws:kms"
    error_message = "the artifact bucket must default to SSE-KMS with the customer-managed key"
  }

  assert {
    condition     = length(aws_kms_key.pipeline) == 0
    error_message = "a supplied kms_key_arn must not create another key"
  }
}
