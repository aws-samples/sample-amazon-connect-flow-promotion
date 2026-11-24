# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# SOURCE stack offline tests: `terraform test` with a mocked AWS provider - no
# credentials, no API calls, nothing created (mocked `apply` only resolves
# computed values). They check the wiring (names, env vars, IAM
# scoping, event pattern) that `terraform validate` cannot evaluate.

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
  mock_resource "aws_connect_instance" {
    defaults = { arn = "arn:aws:connect:us-east-1:123456789012:instance/00000000-0000-0000-0000-00000000aaaa" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-east-1:123456789012:mock-dlq" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:123456789012:function:mock" }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:123456789012:rule/mock" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::mock-bucket" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:123456789012:mock-topic" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/mock" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:123456789012:log-group:mock" }
  }
}

variables {
  aws_region            = "us-east-1"
  name_prefix           = "connect-flows"
  source_env            = "dev01"
  exporter_package_path = "./tests/fixtures/placeholder-package.txt"

  # Pin everything the assertions depend on so a local terraform.tfvars cannot change them.
  allowed_account_ids      = []
  create_connect_instance  = true
  enable_export_event_rule = true
  create_cloudtrail        = false
  destination_account_ids  = []
  enable_codecommit        = false
  export_bucket_name       = null
  bitbucket                = { enabled = false }
}

run "default_plan" {
  command = apply # mocked provider: nothing is created

  assert {
    condition     = module.exporter.function_name == "connect-flows-dev01-flow-exporter"
    error_message = "exporter name must derive from name_prefix + source_env"
  }

  assert {
    condition     = aws_s3_bucket.exports.bucket == "connect-flows-exports-123456789012-us-east-1"
    error_message = "bucket name must be derived from account and region"
  }

  assert {
    condition     = local.exporter_env["INFRA_ENV"] == "dev01" && local.exporter_env["BITBUCKET_PUSH_ENABLED"] == "false"
    error_message = "exporter env must carry INFRA_ENV and push disabled by default"
  }

  assert {
    condition     = !contains(keys(local.exporter_env), "AWS_REGION")
    error_message = "AWS_REGION is reserved by Lambda and must not be set"
  }

  assert {
    condition     = length(aws_cloudwatch_event_rule.connect_changes) == 1 && length(aws_secretsmanager_secret.bitbucket) == 0
    error_message = "export rule on, optional resources off by default"
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_rule.connect_changes[0].event_pattern, "errorCode")
    error_message = "export rule must ignore rejected (errorCode) API calls"
  }

  assert {
    condition     = !strcontains(data.aws_iam_policy_document.exports_bucket.json, "ImporterList")
    error_message = "no cross-account grant unless destination_account_ids is set"
  }
}

run "cross_account_destination" {
  command = plan

  variables {
    destination_account_ids = ["123456789012", "123456789015"]
    destination_name_prefix = "dest-flows"
  }

  assert {
    condition     = length(local.cross_account_ids) == 1 && contains(local.cross_account_ids, "123456789015")
    error_message = "the current account is ignored; only other accounts get a bucket-policy grant"
  }
}

run "existing_instance_with_options" {
  command = apply # mocked provider: nothing is created

  variables {
    create_connect_instance    = false
    source_connect_instance_id = "11111111-2222-3333-4444-555555555555"
    bitbucket = {
      enabled  = true
      base_url = "https://bitbucket.example.com"
      project  = "CONNECT"
      repo     = "connect-flows"
    }
  }

  assert {
    condition     = length(module.connect_source) == 0
    error_message = "existing instance: no Connect instance created"
  }

  assert {
    # checkov:skip=CKV_SECRET_6:This is the Secrets Manager secret NAME, not a secret value
    condition     = local.exporter_env["BITBUCKET_AUTH_SECRET_NAME"] == "connect-flows/bitbucket/credentials"
    error_message = "secret name must derive from name_prefix"
  }

  assert {
    condition     = strcontains(aws_cloudwatch_event_rule.connect_changes[0].event_pattern, "11111111-2222-3333-4444-555555555555")
    error_message = "export rule must be scoped to the source instance (prevents an import -> export loop)"
  }
}

run "missing_existing_instance_rejected" {
  command = plan

  variables {
    create_connect_instance = false
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "codecommit_is_opt_in" {
  command = plan

  assert {
    condition     = length(aws_codecommit_repository.flows) == 0 && !contains(keys(local.exporter_env), "CODECOMMIT_REPOSITORY")
    error_message = "the CodeCommit repository and the exporter settings must be opt-in"
  }
}

run "codecommit_enabled_configures_the_exporter" {
  command = apply # mocked provider: nothing is created

  variables {
    enable_codecommit = true
  }

  assert {
    condition     = aws_codecommit_repository.flows[0].repository_name == "connect-flows-flows"
    error_message = "repository name must derive from name_prefix"
  }

  assert {
    condition     = local.exporter_env["CODECOMMIT_REPOSITORY"] == "connect-flows-flows" && local.exporter_env["CODECOMMIT_BRANCH"] == "main"
    error_message = "the exporter must be told which repository and branch to commit to"
  }
}

run "codecommit_existing_repository" {
  command = plan

  variables {
    enable_codecommit = true
    repo_create       = false
    repo_name         = "my-existing-repo"
    repo_branch       = "release"
  }

  assert {
    condition     = length(aws_codecommit_repository.flows) == 0 && local.exporter_env["CODECOMMIT_REPOSITORY"] == "my-existing-repo" && local.exporter_env["CODECOMMIT_BRANCH"] == "release"
    error_message = "repo_create = false must reuse the named repository and branch"
  }
}

run "bitbucket_plain_http_rejected" {
  command = plan

  variables {
    bitbucket = {
      enabled  = true
      base_url = "http://bitbucket.example.com"
      project  = "CONNECT"
      repo     = "connect-flows"
    }
  }

  expect_failures = [var.bitbucket]
}

run "bitbucket_unknown_ssl_verify_rejected" {
  command = plan

  variables {
    bitbucket = {
      enabled    = true
      base_url   = "https://bitbucket.example.com"
      project    = "CONNECT"
      repo       = "connect-flows"
      ssl_verify = "no"
    }
  }

  expect_failures = [var.bitbucket]
}
