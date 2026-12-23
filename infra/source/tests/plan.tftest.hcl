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
    defaults = { region = "us-east-1" }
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
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-00000000kkkk" }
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
  destination_environments = {}
  enable_codecommit        = false
  export_bucket_name       = null
  bitbucket                = { enabled = false }
  kms_key_arn              = null

  archive_superseded_exports    = true
  git_publish_required          = true
  bulk_export_continuation      = true
  metrics_namespace             = "ConnectFlowPromotion"
  reconcile_schedule_expression = "rate(1 day)"
  enable_alarms                 = true
  alarm_topic_arn               = null
  alarm_emails                  = []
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
    condition     = alltrue([for st in data.aws_iam_policy_document.exports_bucket.statement : !startswith(coalesce(st.sid, "-"), "Importer") && st.sid != "DenyImporterWrites"])
    error_message = "no destination grants unless destination_environments (or the deprecated destination_account_ids) is set"
  }

  assert {
    condition = (
      local.exporter_env["ARCHIVE_ROOT"] == "archive"
      && local.exporter_env["ARCHIVE_SUPERSEDED_EXPORTS"] == "true"
      && local.exporter_env["GIT_PUBLISH_REQUIRED"] == "true"
      && local.exporter_env["BULK_EXPORT_CONTINUATION"] == "true"
      && local.exporter_env["METRICS_NAMESPACE"] == "ConnectFlowPromotion"
    )
    error_message = "exporter env must carry the archive, Git-required, continuation and metrics settings"
  }
}

run "exporter_iam_for_archiving_and_continuation" {
  command = apply # mocked provider: nothing is created

  assert {
    condition = one([for st in data.aws_iam_policy_document.exporter.statement : st if st.sid == "ContinueBulkExport"]).resources == toset([
      "arn:aws:lambda:us-east-1:123456789012:function:connect-flows-dev01-flow-exporter",
    ])
    error_message = "the exporter may invoke only itself (ARN built from the name, no dependency cycle)"
  }

  assert {
    condition = alltrue([
      for c in one([for st in data.aws_iam_policy_document.exporter.statement : st if st.sid == "ListExports"]).condition :
      c.test == "StringLike" && c.variable == "s3:prefix" && c.values == tolist(["connect-exports/*"])
    ])
    error_message = "the exporter may list only the export prefix"
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.exporter.statement : st if st.sid == "MoveSupersededExports"]).resources == toset(["arn:aws:s3:::mock-bucket/connect-exports/*"])
      && contains(one([for st in data.aws_iam_policy_document.exporter.statement : st if st.sid == "MoveSupersededExports"]).actions, "s3:DeleteObject")
      && one([for st in data.aws_iam_policy_document.exporter.statement : st if st.sid == "ArchiveSupersededExports"]).resources == toset(["arn:aws:s3:::mock-bucket/archive/superseded/*"])
    )
    error_message = "delete only on the export prefix, archive writes only under <archive_root>/superseded/"
  }
}

run "exporter_iam_without_archiving_or_continuation" {
  command = apply # mocked provider: nothing is created

  variables {
    archive_superseded_exports = false
    bulk_export_continuation   = false
  }

  assert {
    condition = length([
      for st in data.aws_iam_policy_document.exporter.statement : st
      if contains(["ListExports", "MoveSupersededExports", "ArchiveSupersededExports", "ContinueBulkExport"], st.sid)
    ]) == 0
    error_message = "archive and self-invoke permissions must follow their switches"
  }

  assert {
    condition     = local.exporter_env["ARCHIVE_SUPERSEDED_EXPORTS"] == "false" && local.exporter_env["BULK_EXPORT_CONTINUATION"] == "false"
    error_message = "the switches must reach the exporter environment"
  }
}

run "destination_environments_get_exact_read_only_grants" {
  command = apply # mocked provider: nothing is created

  variables {
    destination_environments = {
      test01  = "123456789015"
      prod    = "123456789016"
      staging = "123456789012" # same account: deny only
    }
  }

  assert {
    condition     = sort(keys(local.cross_account_importers)) == sort(["prod", "test01"])
    error_message = "only other accounts get allow grants"
  }

  assert {
    condition = alltrue([
      for c in one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterReadExportstest01"]).condition :
      c.test == "StringEquals" && c.variable == "aws:PrincipalArn" && c.values == tolist(["arn:aws:iam::123456789015:role/connect-flows-test01-flow-importer-role"])
    ])
    error_message = "the grant must pin the exact importer role ARN with StringEquals"
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterReadExportstest01"]).actions == toset(["s3:GetObject", "s3:GetObjectTagging"])
      && one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterReadExportstest01"]).resources == toset(["arn:aws:s3:::mock-bucket/connect-exports/*"])
    )
    error_message = "exports are read-only for destination importers"
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterMappingtest01"]).resources == toset(["arn:aws:s3:::mock-bucket/connect-flow-promotion/flow-mappings/test01.json"])
      && one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterMappingtest01"]).actions == toset(["s3:GetObject", "s3:PutObject"])
    )
    error_message = "an importer may write only its own environment's mapping document"
  }

  assert {
    condition = alltrue(flatten([
      for st in data.aws_iam_policy_document.exports_bucket.statement : [
        for a in st.actions : !contains(["s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"], a) || st.sid == "DenyImporterWrites" || startswith(st.sid, "ImporterMapping")
      ]
    ]))
    error_message = "no allow statement may grant destination importers writes or deletes outside their mapping document"
  }

  assert {
    condition = one([for c in one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "DenyImporterWrites"]).condition : c.values]) == tolist([
      "arn:aws:iam::123456789012:role/connect-flows-staging-flow-importer-role",
      "arn:aws:iam::123456789015:role/connect-flows-test01-flow-importer-role",
      "arn:aws:iam::123456789016:role/connect-flows-prod-flow-importer-role",
    ])
    error_message = "every listed importer role, same account included, must be denied export and archive writes"
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "DenyImporterWrites"]).effect == "Deny"
      && one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "DenyImporterWrites"]).resources == toset(["arn:aws:s3:::mock-bucket/connect-exports/*", "arn:aws:s3:::mock-bucket/archive/*"])
    )
    error_message = "the deny must cover the export prefix and the archive root"
  }

  assert {
    condition     = length([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterListstaging"]) == 0
    error_message = "a same-account destination needs no allow grant"
  }
}

run "cross_account_destination_deprecated" {
  command = plan

  variables {
    destination_account_ids = ["123456789012", "123456789015"]
    destination_name_prefix = "dest-flows"
  }

  # The deprecation is reported as a check warning (an error inside terraform test).
  expect_failures = [check.deprecated_destination_account_ids]

  assert {
    condition     = length(local.cross_account_ids) == 1 && contains(local.cross_account_ids, "123456789015")
    error_message = "the current account is ignored; only other accounts get a bucket-policy grant"
  }
}

run "deprecated_destination_account_ids_are_read_only" {
  command = apply # mocked provider: nothing is created

  variables {
    destination_account_ids = ["123456789015"]
  }

  expect_failures = [check.deprecated_destination_account_ids]

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterReadExports123456789015"]).actions == toset(["s3:GetObject", "s3:GetObjectTagging"])
      && one([for st in data.aws_iam_policy_document.exports_bucket.statement : st if st.sid == "ImporterReadExports123456789015"]).resources == toset(["arn:aws:s3:::mock-bucket/connect-exports/*"])
    )
    error_message = "the deprecated input keeps read-only access to the export prefix only"
  }
}

run "destination_environment_with_bad_account_rejected" {
  command = plan

  variables {
    destination_environments = { test01 = "12345" }
  }

  expect_failures = [var.destination_environments]
}

run "reconciliation_schedule_on_by_default" {
  command = apply # mocked provider: nothing is created

  assert {
    condition     = aws_cloudwatch_event_rule.reconcile[0].schedule_expression == "rate(1 day)" && aws_cloudwatch_event_rule.reconcile[0].name == "connect-flows-dev01-reconcile"
    error_message = "the daily reconciliation rule must exist by default"
  }

  assert {
    condition = jsondecode(aws_cloudwatch_event_target.reconcile[0].input) == {
      action         = "bulk_export"
      resource_types = ["contact_flow_module", "view", "contact_flow"]
    }
    error_message = "the reconciliation must request an explicit bulk export of all three types, modules first"
  }

  assert {
    condition     = aws_lambda_permission.exporter_from_reconcile[0].source_arn == aws_cloudwatch_event_rule.reconcile[0].arn && aws_lambda_permission.exporter_from_reconcile[0].principal == "events.amazonaws.com"
    error_message = "only the reconciliation rule may invoke the exporter through this permission"
  }

  assert {
    condition     = length(local.exporter_dlq_event_sources) == 2 && contains(local.exporter_dlq_event_sources, aws_cloudwatch_event_rule.reconcile[0].arn)
    error_message = "the reconciliation rule must be allowed to dead-letter into the exporter DLQ"
  }
}

run "reconciliation_schedule_disabled" {
  command = plan

  variables {
    reconcile_schedule_expression = null
  }

  assert {
    condition = (
      length(aws_cloudwatch_event_rule.reconcile) == 0
      && length(aws_cloudwatch_event_target.reconcile) == 0
      && length(aws_lambda_permission.exporter_from_reconcile) == 0
      && length(local.exporter_dlq_event_sources) == 1
    )
    error_message = "null reconcile_schedule_expression must create no schedule"
  }
}

run "reconciliation_schedule_rejects_bad_expression" {
  command = plan

  variables {
    reconcile_schedule_expression = "every day"
  }

  expect_failures = [var.reconcile_schedule_expression]
}

run "alarms_on_by_default_with_own_cmk" {
  command = apply # mocked provider: nothing is created

  assert {
    condition = toset(module.exporter.alarm_names) == toset([
      "connect-flows-dev01-flow-exporter-errors",
      "connect-flows-dev01-flow-exporter-dlq-messages",
      "connect-flows-dev01-flow-exporter-ExportFailures",
      "connect-flows-dev01-flow-exporter-GitPublishFailures",
      "connect-flows-dev01-flow-exporter-BulkExportIncomplete",
    ])
    error_message = "the exporter must alarm on errors, DLQ messages and its three failure metrics"
  }

  assert {
    condition     = length(module.alarm_topic) == 1 && local.alarm_actions == tolist([module.alarm_topic[0].topic_arn]) && output.alarm_topic_arn == module.alarm_topic[0].topic_arn
    error_message = "the stack must create its alarm topic and point the alarms and the output at it"
  }

  assert {
    condition = one([
      for st in jsondecode(module.alarm_topic[0].kms_key_policy).Statement : st
      if st.Sid == "CloudWatchAlarmsPublish"
      && st.Principal.Service == "cloudwatch.amazonaws.com"
      && toset(st.Action) == toset(["kms:Decrypt", "kms:GenerateDataKey*"])
      && st.Condition.StringEquals["aws:SourceAccount"] == "123456789012"
      && st.Condition.ArnLike["aws:SourceArn"] == "arn:aws:cloudwatch:us-east-1:123456789012:alarm:connect-flows-dev01-*"
    ]) != null
    error_message = "the created key must let CloudWatch use it for this stack's alarms only (aws:SourceAccount + aws:SourceArn)"
  }

  assert {
    condition     = module.alarm_topic[0].kms_key_arn == "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-00000000kkkk"
    error_message = "the topic must be encrypted with the created key"
  }
}

run "alarms_use_the_given_kms_key" {
  command = apply # mocked provider: nothing is created

  variables {
    kms_key_arn = "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
  }

  assert {
    condition     = module.alarm_topic[0].kms_key_policy == null && module.alarm_topic[0].kms_key_arn == "arn:aws:kms:us-east-1:123456789012:key/11111111-2222-3333-4444-555555555555"
    error_message = "with kms_key_arn the stack must not create a key and must encrypt the topic with the given one"
  }
}

run "alarms_use_an_external_topic" {
  command = apply # mocked provider: nothing is created

  variables {
    alarm_topic_arn = "arn:aws:sns:us-east-1:123456789012:ops-alarms"
  }

  assert {
    condition     = length(module.alarm_topic) == 0 && local.alarm_actions == tolist(["arn:aws:sns:us-east-1:123456789012:ops-alarms"]) && length(module.exporter.alarm_names) == 5
    error_message = "an external topic replaces the stack's topic"
  }
}

run "alarm_emails_with_external_topic_rejected" {
  command = plan

  variables {
    alarm_topic_arn = "arn:aws:sns:us-east-1:123456789012:ops-alarms"
    alarm_emails    = ["ops@example.com"]
  }

  expect_failures = [terraform_data.alarm_inputs]
}

run "alarms_disabled" {
  command = apply # mocked provider: nothing is created

  variables {
    enable_alarms = false
  }

  assert {
    condition     = length(module.alarm_topic) == 0 && length(module.exporter.alarm_names) == 0 && output.alarm_topic_arn == null
    error_message = "enable_alarms = false must create no topic, key or alarm"
  }
}

run "metrics_namespace_rejects_aws_prefix" {
  command = plan

  variables {
    metrics_namespace = "AWS/Lambda"
  }

  expect_failures = [var.metrics_namespace]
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
  assert {
    condition     = local.exporter_environment["CONNECT_INSTANCE_ID"] == "11111111-2222-3333-4444-555555555555"
    error_message = "the exporter needs CONNECT_INSTANCE_ID, or the reconciliation bulk_export is rejected with 400"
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
