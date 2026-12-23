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
  pipeline_role_name         = null
  kms_key_arn                = null

  archive_after_import           = null
  rollback_on_failure            = true
  preflight                      = true
  create_version_before_update   = true
  release_alias_name             = ""
  import_unpublished             = false
  allowed_override_accounts      = []
  metrics_namespace              = "ConnectFlowPromotion"
  dump_invalid_module_content    = false
  mapping_table_name             = null
  import_notification_topic_name = null
  plan_retention_days            = 7
  enable_alarms                  = true
  alarm_topic_arn                = null
  alarm_emails                   = []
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

  assert {
    condition = (
      local.importer_env["ARCHIVE_AFTER_IMPORT"] == "false"
      && local.importer_env["ROLLBACK_ON_FAILURE"] == "true"
      && local.importer_env["PREFLIGHT"] == "true"
      && local.importer_env["CREATE_VERSION_BEFORE_UPDATE"] == "true"
      && local.importer_env["IMPORT_UNPUBLISHED"] == "false"
      && local.importer_env["PLAN_PREFIX"] == "plans"
      && local.importer_env["METRICS_NAMESPACE"] == "ConnectFlowPromotion"
    )
    error_message = "importer env must carry the hardening settings (no archiving in a bucket this stack does not own)"
  }

  assert {
    condition     = !contains(keys(local.importer_env), "RELEASE_ALIAS_NAME") && !contains(keys(local.importer_env), "ALLOWED_OVERRIDE_ACCOUNTS")
    error_message = "empty optional settings must be dropped, not set to an empty string"
  }

  assert {
    condition     = aws_sns_topic.import_notifications.name == "connect-flows-test01-import-notifications"
    error_message = "the notification topic name must include target_env (two destination stacks may share an account)"
  }
}

run "importer_iam_read_only_without_archiving" {
  command = apply # mocked provider: nothing is created

  assert {
    condition = one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ReadTemplates"]).resources == toset([
      "arn:aws:s3:::connect-flows-exports-123456789012-us-east-1/connect-exports/*",
      "arn:aws:s3:::connect-flows-exports-123456789012-us-east-1/plans/*",
    ])
    error_message = "the importer must read exports and plan deliveries"
  }

  assert {
    condition = alltrue(flatten([
      for st in data.aws_iam_policy_document.importer.statement : [
        for a in st.actions : !contains(["s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"], a)
      ]
    ]))
    error_message = "without archiving, diagnostics or an S3 mapping store the importer must not write or delete objects"
  }

  assert {
    condition = (
      alltrue([
        for a in ["connect:CreateContactFlowVersion", "connect:CreateContactFlowModuleVersion", "connect:CreateViewVersion"] :
        contains(one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions, a)
      ])
      && length([for a in one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions : a if strcontains(a, "Alias")]) == 0
    )
    error_message = "version-before-update needs the three Create*Version actions; alias actions only with release_alias_name"
  }
}

run "archive_follows_import_bucket_ownership" {
  command = apply # mocked provider: nothing is created

  variables {
    create_import_bucket = true
  }

  assert {
    condition     = local.importer_env["ARCHIVE_AFTER_IMPORT"] == "true"
    error_message = "the importer archives by default in a bucket this stack owns"
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ArchiveImportedTemplates"]).resources == toset(["arn:aws:s3:::connect-flows-imports-123456789012-us-east-1/archive/*"])
      && one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "RemoveImportedTemplates"]).resources == toset(["arn:aws:s3:::connect-flows-imports-123456789012-us-east-1/connect-exports/*"])
      && one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "RemoveImportedTemplates"]).actions == toset(["s3:DeleteObject"])
    )
    error_message = "archiving needs writes under archive_root and deletes on the export prefix only"
  }

  assert {
    condition = one([
      for r in aws_s3_bucket_lifecycle_configuration.imports[0].rule : r
      if r.id == "expire-plans" && r.filter[0].prefix == "plans/" && r.expiration[0].days == 7
    ]) != null
    error_message = "plan deliveries must expire after plan_retention_days"
  }
}

run "archive_after_import_overrides_the_default" {
  command = apply # mocked provider: nothing is created

  variables {
    create_import_bucket = true
    archive_after_import = false
  }

  assert {
    condition = (
      local.importer_env["ARCHIVE_AFTER_IMPORT"] == "false"
      && length([for st in data.aws_iam_policy_document.importer.statement : st if contains(["ArchiveImportedTemplates", "RemoveImportedTemplates"], st.sid)]) == 0
    )
    error_message = "archive_after_import = false must switch archiving and its permissions off"
  }
}

run "release_alias_grants_alias_actions" {
  command = apply # mocked provider: nothing is created

  variables {
    release_alias_name           = "live"
    create_version_before_update = false
  }

  assert {
    condition     = local.importer_env["RELEASE_ALIAS_NAME"] == "live" && local.importer_env["CREATE_VERSION_BEFORE_UPDATE"] == "false"
    error_message = "the release alias must reach the importer"
  }

  assert {
    condition = alltrue([
      for a in [
        "connect:CreateContactFlowVersion", "connect:CreateContactFlowModuleVersion",
        "connect:ListContactFlowAliases", "connect:DescribeContactFlowAlias", "connect:CreateContactFlowAlias", "connect:UpdateContactFlowAlias",
        "connect:ListContactFlowModuleAliases", "connect:DescribeContactFlowModuleAlias", "connect:CreateContactFlowModuleAlias", "connect:UpdateContactFlowModuleAlias",
      ] : contains(one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions, a)
    ])
    error_message = "a release needs the flow/module version actions and alias create/update/describe/list"
  }

  assert {
    condition     = !contains(one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions, "connect:CreateViewVersion")
    error_message = "views are not released, so no view version without the snapshot"
  }

  assert {
    condition     = length([for a in one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions : a if startswith(a, "connect:Delete")]) == 0
    error_message = "the importer must never get a Connect delete action"
  }
}

run "no_version_actions_when_both_off" {
  command = apply # mocked provider: nothing is created

  variables {
    create_version_before_update = false
  }

  assert {
    condition     = length([for a in one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "ManageTargetConnectInstance"]).actions : a if strcontains(a, "Version") || strcontains(a, "Alias")]) == 0
    error_message = "no version or alias actions without the snapshot or a release alias"
  }
}

run "release_alias_rejects_reserved_names" {
  command = plan

  variables {
    release_alias_name = "$LATEST"
  }

  expect_failures = [var.release_alias_name]
}

run "override_accounts_and_unpublished_reach_the_importer" {
  command = plan

  variables {
    allowed_override_accounts = ["123456789015", "123456789016"]
    import_unpublished        = true
    rollback_on_failure       = false
    preflight                 = false
  }

  assert {
    condition = (
      local.importer_env["ALLOWED_OVERRIDE_ACCOUNTS"] == "123456789015,123456789016"
      && local.importer_env["IMPORT_UNPUBLISHED"] == "true"
      && local.importer_env["ROLLBACK_ON_FAILURE"] == "false"
      && local.importer_env["PREFLIGHT"] == "false"
    )
    error_message = "override accounts, unpublished, rollback and preflight settings must reach the importer"
  }
}

run "s3_mapping_store_and_diagnostics_are_scoped" {
  command = apply # mocked provider: nothing is created

  variables {
    mapping_storage             = "s3"
    dump_invalid_module_content = true
  }

  assert {
    condition = (
      one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "MappingS3"]).resources == toset(["arn:aws:s3:::connect-flows-exports-123456789012-us-east-1/connect-flow-promotion/flow-mappings/test01.json"])
      && one([for st in data.aws_iam_policy_document.importer.statement : st if st.sid == "WriteInvalidModuleDiagnostics"]).resources == toset(["arn:aws:s3:::connect-flows-exports-123456789012-us-east-1/archive/invalid-modules/test01/*"])
    )
    error_message = "mapping and diagnostics writes must be limited to this environment's key / folder"
  }
}

run "env_scoped_names_and_overrides" {
  command = apply # mocked provider: nothing is created

  variables {
    mapping_storage = "dynamodb"
  }

  assert {
    condition     = aws_dynamodb_table.mappings[0].name == "connect-flows-test01-flow-mappings" && local.importer_env["MAPPING_TABLE_NAME"] == "connect-flows-test01-flow-mappings"
    error_message = "the mapping table name must include target_env"
  }
}

run "legacy_names_can_be_kept" {
  command = plan

  variables {
    mapping_storage                = "dynamodb"
    mapping_table_name             = "connect-flows-flow-mappings"
    import_notification_topic_name = "connect-flows-import-notifications"
  }

  assert {
    condition     = aws_dynamodb_table.mappings[0].name == "connect-flows-flow-mappings" && aws_sns_topic.import_notifications.name == "connect-flows-import-notifications"
    error_message = "the override variables must keep names created before they included target_env"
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

run "own_import_bucket_allows_the_s3_trigger" {
  command = plan

  variables {
    create_import_bucket     = true
    enable_s3_import_trigger = true
    source_region            = "us-west-2" # ignored: the importer reads its own bucket
  }

  assert {
    condition     = length(aws_s3_bucket.imports) == 1 && length(aws_s3_bucket_notification.exports) == 1
    error_message = "import bucket and its S3 trigger must be created (a local bucket always allows the trigger)"
  }
}

run "own_import_bucket_and_promotion_role" {
  command = apply # mocked provider: nothing is created

  variables {
    create_import_bucket = true
    pipeline_account_ids = ["123456789015"]
    source_region        = "us-west-2" # ignored: the importer reads its own bucket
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
    condition     = length(aws_s3_bucket.imports) == 1 && length(aws_s3_bucket_notification.exports) == 0
    error_message = "a pipeline environment has its import bucket but no S3 trigger"
  }

  assert {
    condition     = length(aws_iam_role.promotion) == 1 && aws_iam_role.promotion[0].name == "connect-flows-test01-promotion"
    error_message = "promotion role must exist for the listed pipeline account"
  }

  assert {
    condition = (
      one(data.aws_iam_policy_document.promotion_trust[0].statement).actions == toset(["sts:AssumeRole", "sts:SetSourceIdentity"])
      && one(one(data.aws_iam_policy_document.promotion_trust[0].statement).principals).identifiers == toset(["arn:aws:iam::123456789015:root"])
    )
    error_message = "the trust must allow AssumeRole and SetSourceIdentity from the pipeline account only"
  }

  assert {
    condition = alltrue([
      for c in one(data.aws_iam_policy_document.promotion_trust[0].statement).condition :
      c.test == "StringEquals" && c.variable == "aws:PrincipalArn" && c.values == tolist(["arn:aws:iam::123456789015:role/connect-flows-test01-promote-codebuild"])
    ])
    error_message = "the trust must pin the pipeline's exact CodeBuild role ARN (no wildcard)"
  }

  assert {
    condition = one([for st in data.aws_iam_policy_document.promotion[0].statement : st if st.sid == "DeliverTemplates"]).resources == toset([
      "arn:aws:s3:::connect-flows-imports-123456789012-us-east-1/connect-exports/*",
      "arn:aws:s3:::connect-flows-imports-123456789012-us-east-1/plans/*",
    ])
    error_message = "the promotion role may write templates and plan deliveries, nothing else"
  }

  assert {
    condition     = output.promotion_trusted_role_arns == tolist(["arn:aws:iam::123456789015:role/connect-flows-test01-promote-codebuild"])
    error_message = "the trusted role ARNs must be published for the pipeline stack"
  }
}

run "pipeline_role_name_override" {
  command = apply # mocked provider: nothing is created

  variables {
    create_import_bucket = true
    pipeline_account_ids = ["123456789015"]
    pipeline_role_name   = "custom-promote-role"
  }

  assert {
    condition     = one(one(data.aws_iam_policy_document.promotion_trust[0].statement).condition).values == tolist(["arn:aws:iam::123456789015:role/custom-promote-role"])
    error_message = "pipeline_role_name must replace the default trusted role name"
  }
}

run "pipeline_with_s3_trigger_rejected" {
  command = plan

  variables {
    create_import_bucket     = true
    pipeline_account_ids     = ["123456789015"]
    enable_s3_import_trigger = true
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "pipeline_with_import_schedule_rejected" {
  command = plan

  variables {
    create_import_bucket       = true
    pipeline_account_ids       = ["123456789015"]
    import_schedule_expression = "rate(1 day)"
  }

  expect_failures = [terraform_data.instance_inputs]
}

run "alarms_on_by_default_with_own_cmk" {
  command = apply # mocked provider: nothing is created

  assert {
    condition = toset(module.importer.alarm_names) == toset([
      "connect-flows-test01-flow-importer-errors",
      "connect-flows-test01-flow-importer-dlq-messages",
      "connect-flows-test01-flow-importer-ResourcesFailed",
      "connect-flows-test01-flow-importer-ResourcesRolledBack",
      "connect-flows-test01-flow-importer-LeftoverStubs",
    ])
    error_message = "the importer must alarm on errors, DLQ messages and its three failure metrics"
  }

  assert {
    condition     = length(module.alarm_topic) == 1 && output.alarm_topic_arn == module.alarm_topic[0].topic_arn && local.alarm_actions == tolist([module.alarm_topic[0].topic_arn])
    error_message = "the stack must create its alarm topic and point the alarms and the output at it"
  }

  assert {
    condition = one([
      for st in jsondecode(module.alarm_topic[0].kms_key_policy).Statement : st
      if st.Sid == "CloudWatchAlarmsPublish"
      && st.Principal.Service == "cloudwatch.amazonaws.com"
      && toset(st.Action) == toset(["kms:Decrypt", "kms:GenerateDataKey*"])
      && st.Condition.StringEquals["aws:SourceAccount"] == "123456789012"
      && st.Condition.ArnLike["aws:SourceArn"] == "arn:aws:cloudwatch:us-east-1:123456789012:alarm:connect-flows-test01-*"
    ]) != null
    error_message = "the created key must let CloudWatch use it for this stack's alarms only (aws:SourceAccount + aws:SourceArn)"
  }
}

run "alarms_disabled" {
  command = apply # mocked provider: nothing is created

  variables {
    enable_alarms = false
  }

  assert {
    condition     = length(module.alarm_topic) == 0 && length(module.importer.alarm_names) == 0 && output.alarm_topic_arn == null
    error_message = "enable_alarms = false must create no topic, key or alarm"
  }
}

run "alarms_use_an_external_topic" {
  command = apply # mocked provider: nothing is created

  variables {
    alarm_topic_arn = "arn:aws:sns:us-east-1:123456789012:ops-alarms"
  }

  assert {
    condition     = length(module.alarm_topic) == 0 && local.alarm_actions == tolist(["arn:aws:sns:us-east-1:123456789012:ops-alarms"]) && length(module.importer.alarm_names) == 5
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

run "plan_retention_must_be_positive" {
  command = plan

  variables {
    plan_retention_days = 0
  }

  expect_failures = [var.plan_retention_days]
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
