# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# DESTINATION stack offline tests: `terraform test` with a mocked AWS provider - no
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
  target_env            = "test01"
  importer_package_path = "./tests/fixtures/placeholder-package.txt"

  # Pin everything the assertions depend on so a local terraform.tfvars cannot change them.
  allowed_account_ids        = []
  create_connect_instance    = true
  mapping_storage            = "parameter_store"
  enable_s3_import_trigger   = false
  import_schedule_expression = null
  source_account_id          = null
  source_region              = null
  export_bucket_name         = null
  source_connect_instance_id = null
  create_import_bucket       = false
  pipeline_account_ids       = []
}

run "default_plan" {
  command = apply # mocked provider: nothing is created

  assert {
    condition     = module.importer.function_name == "connect-flows-test01-flow-importer"
    error_message = "importer name must derive from name_prefix + target_env"
  }

  assert {
    condition     = local.export_bucket_name == "connect-flows-exports-123456789012-us-east-1"
    error_message = "same account/region: bucket name must match the one the source stack derives"
  }

  assert {
    condition     = local.importer_env["S3_BUCKET"] == local.export_bucket_name && local.importer_env["SOURCE_ENV"] == "dev01" && local.importer_env["TARGET_ENV"] == "test01"
    error_message = "importer env must carry bucket, SOURCE_ENV and TARGET_ENV"
  }

  assert {
    condition     = local.importer_env["SNS_NOTIFICATION_TOPIC_ARN"] != "" && !contains(keys(local.importer_env), "AWS_REGION")
    error_message = "importer must use SNS_NOTIFICATION_TOPIC_ARN and not set AWS_REGION"
  }

  assert {
    condition     = length(aws_s3_bucket_notification.exports) == 0 && length(aws_dynamodb_table.mappings) == 0
    error_message = "optional resources must be off by default"
  }
}

run "other_account_and_region_bucket" {
  command = plan

  variables {
    source_account_id = "123456789015"
    source_region     = "us-west-2"
  }

  assert {
    condition     = local.export_bucket_name == "connect-flows-exports-123456789015-us-west-2"
    error_message = "bucket name must be derived from the source account and region"
  }
}

run "explicit_bucket_name_wins" {
  command = plan

  variables {
    export_bucket_name = "my-existing-bucket"
    source_name_prefix = "other"
  }

  assert {
    condition     = local.export_bucket_name == "my-existing-bucket" && local.export_bucket_arn == "arn:aws:s3:::my-existing-bucket"
    error_message = "an explicit bucket name must override derivation"
  }
}

run "existing_instance_with_options" {
  command = apply # mocked provider: nothing is created

  variables {
    create_connect_instance    = false
    target_connect_instance_id = "99999999-8888-7777-6666-555555555555"
    mapping_storage            = "dynamodb"
    enable_s3_import_trigger   = true
    import_schedule_expression = "rate(1 day)"
  }

  assert {
    condition     = local.target_instance_arn == "arn:aws:connect:us-east-1:123456789012:instance/99999999-8888-7777-6666-555555555555"
    error_message = "target ARN must be built from partition/region/account/instance"
  }

  assert {
    condition     = length(module.connect_target) == 0 && length(aws_dynamodb_table.mappings) == 1 && length(aws_s3_bucket_notification.exports) == 1
    error_message = "existing instance: none created; dynamodb store and S3 trigger created"
  }

  assert {
    condition     = jsondecode(aws_cloudwatch_event_target.batch_import[0].input).action == "batch_import"
    error_message = "schedule must send a batch_import payload"
  }
}

run "same_instance_rejected" {
  command = plan

  variables {
    create_connect_instance    = false
    target_connect_instance_id = "11111111-2222-3333-4444-555555555555"
    source_connect_instance_id = "11111111-2222-3333-4444-555555555555"
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "same_env_rejected" {
  command = plan

  variables {
    target_env = "dev01"
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "s3_trigger_rejected_for_remote_bucket" {
  command = plan

  variables {
    source_region            = "us-west-2"
    enable_s3_import_trigger = true
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "missing_existing_instance_rejected" {
  command = plan

  variables {
    create_connect_instance = false
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "own_import_bucket_and_promotion_role" {
  command = apply # mocked provider: nothing is created

  variables {
    create_import_bucket     = true
    pipeline_account_ids     = ["123456789015"]
    enable_s3_import_trigger = true
    source_region            = "us-west-2" # ignored: the importer reads its own bucket
  }

  assert {
    condition     = local.export_bucket_name == "connect-flows-imports-123456789012-us-east-1"
    error_message = "importer must read the bucket owned by this stack"
  }

  assert {
    condition     = local.importer_env["S3_BUCKET"] == "connect-flows-imports-123456789012-us-east-1"
    error_message = "importer S3_BUCKET must be the import bucket"
  }

  assert {
    condition     = length(aws_s3_bucket.imports) == 1 && length(aws_s3_bucket_notification.exports) == 1
    error_message = "import bucket and its S3 trigger must be created (a local bucket always allows the trigger)"
  }

  assert {
    condition     = length(aws_iam_role.promotion) == 1 && aws_iam_role.promotion[0].name == "connect-flows-test01-promotion"
    error_message = "promotion role must exist for the listed pipeline account"
  }
}

run "no_promotion_role_without_pipeline_accounts" {
  command = plan

  variables {
    create_import_bucket = true
  }

  assert {
    condition     = length(aws_iam_role.promotion) == 0 && length(aws_s3_bucket.imports) == 1
    error_message = "no pipeline account, no promotion role"
  }
}
