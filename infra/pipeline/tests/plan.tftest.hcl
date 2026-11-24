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
    defaults = { name = "us-east-1" }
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
  mock_resource "aws_codebuild_project" {
    defaults = { arn = "arn:aws:codebuild:us-east-1:123456789012:project/mock" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:mock" }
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
    prod   = { account_id = "123456789014", region = "us-west-2" }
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

run "approval_is_on_by_default_and_optional" {
  command = apply

  assert {
    condition     = length(aws_codepipeline.promote["prod"].stage) == 3 && length(aws_codepipeline.promote["test01"].stage) == 2
    error_message = "prod: Source+Approve+Promote; test01 (require_approval = false): Source+Promote"
  }

  assert {
    condition     = [for s in aws_codepipeline.promote["prod"].stage : s.name] == ["Source", "Approve", "Promote"]
    error_message = "stages must run in the order Source, Approve, Promote"
  }
}

run "no_automatic_trigger_and_selection_variables" {
  command = apply

  assert {
    condition     = [for a in aws_codepipeline.promote["prod"].stage[0].action : a.configuration["PollForSourceChanges"]] == ["false"]
    error_message = "promotions must never start from a push"
  }

  assert {
    condition     = toset([for v in aws_codepipeline.promote["prod"].variable : v.name]) == toset(["RESOURCES", "CHANGE_ID", "DRY_RUN", "INCLUDE_DEPENDENCIES"])
    error_message = "pipeline variables select what is promoted"
  }

  assert {
    condition     = length([for v in aws_codepipeline.promote["prod"].variable : v if v.name == "RESOURCES" && (v.default_value == null || v.default_value == "")]) == 1
    error_message = "RESOURCES must be required: an empty selection must not start a promotion"
  }
}

run "build_role_name_matches_the_destination_trust_pattern" {
  command = apply

  assert {
    condition     = aws_iam_role.codebuild["prod"].name == "connect-flows-prod-promote-codebuild"
    error_message = "must match '<prefix>-<env>-promote-*' in the destination's promotion role trust"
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
}

run "customer_managed_key_is_used_everywhere" {
  command = apply

  variables {
    kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition     = aws_cloudwatch_log_group.promote["prod"].kms_key_id == var.kms_key_arn && aws_codebuild_project.promote["prod"].encryption_key == var.kms_key_arn
    error_message = "build logs and the CodeBuild project must use the customer-managed key"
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
