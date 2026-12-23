# Infrastructure (Terraform)

Three independent Terraform root modules. Each has its own state and can be applied, changed or
destroyed without touching the others. Deploying with other tooling (CDK, CloudFormation, SAM,
your own modules)? The Lambdas and `promote.py` work without these stacks: see
[Using your own infrastructure](../README.md#using-your-own-infrastructure).

![AWS architecture: which stack deploys what, in which account](../docs/images/architecture-aws-services.svg)

*Which stack deploys which services, in which account. The image shows the core services; the
Mermaid diagrams in [docs/architecture.md](../docs/architecture.md) show the current detail (Plan
stage, promotions table, alarms, reconciliation schedule).*

| Stack | Deploy in | Creates |
|---|---|---|
| [`source/`](source) | the source (authoring) account | source Connect instance (or uses an existing one), export bucket, exporter Lambda, EventBridge change rule, reconciliation schedule, optional CloudTrail trail, optional CodeCommit repository, optional Bitbucket secret, CloudWatch alarms and an alarm topic |
| [`destination/`](destination) | each target account, once per environment | target Connect instance (or existing), importer Lambda, import notification topic, mapping store, optional own import bucket + promotion role, optional schedule / S3 triggers, CloudWatch alarms and an alarm topic |
| [`pipeline/`](pipeline) | the tooling account (often the source account) | one CodePipeline (Source, Plan, Approve, Promote) + CodeBuild project per target environment, artifact bucket, build roles, promotions table, one approver policy per environment with an Approve stage, KMS key |
| [`modules/`](modules) | - | `connect_instance`, `lambda_function` (role, log group, DLQ, async config, alarms), `alarm_topic` (SNS topic and KMS key that CloudWatch alarms can publish to) |
| [`scripts/`](scripts) | - | `package_lambdas.sh` (builds `build/*.zip`, including `lambdas/shared`), `promote.py` (the pipeline's Plan and Promote step) + tests |

Nothing is hardcoded: account, partition and Region come from the credentials
(`aws_caller_identity`, `aws_partition`, `aws_region`); every name derives from `name_prefix` and the
environment name; globally unique names (buckets, Connect aliases) add the account and Region or a
suffix you choose.

Upgrading a deployment of the initial release? Read [Migration](#migration) first.

## Deployment models

| Model | When | Source stack | Destination stack | Pipeline |
|---|---|---|---|---|
| **Pipeline** (recommended for separate accounts) | each environment is its own account; promotions are reviewed | `enable_codecommit = true` | `create_import_bucket = true`, `pipeline_account_ids = [<tooling>]` | yes |
| Same account, same Region | quick start, labs | defaults | defaults (reads the source bucket) | no |
| Same account, other Region | | `aws_region = A` | `aws_region = B`, `source_region = A` | no |
| Other account, direct read | no pipeline, but separate accounts | `destination_environments = { <target_env> = "<dest account>" }` | `source_account_id`, `source_region` (or `export_bucket_name`) | no |

In the direct-read models the destination reads the **source** bucket. For each entry in
`destination_environments` the source bucket policy admits exactly one role,
`<destination_name_prefix>-<target_env>-flow-importer-role`. That role may read the export prefix
and may read and write its own mapping document `connect-flow-promotion/flow-mappings/<target_env>.json`;
nothing else. The policy also denies every listed role, in any account, all writes and deletes under
the export prefix and the archive root (`DenyImporterWrites`). A lower environment can therefore never
change what a higher one imports. List same-account environments too: they need no grant, but they
get the deny. Because the shared bucket is read-only for importers, `archive_after_import` stays off
there (its default follows `create_import_bucket`).

`destination_account_ids` is deprecated. It still grants read-only access to any role named
`<destination_name_prefix>-*-flow-importer-role` in the listed accounts, without access to a mapping
document, and `terraform plan` prints a warning while it is set. See [Migration](#migration).

In the pipeline model nothing in a target environment depends on the source account.

## Prerequisites

* Terraform >= 1.6 (>= 1.7 to run `terraform test`), AWS provider `>= 6.0.0, < 7.0.0` (`versions.tf`).
  Each stack commits its `.terraform.lock.hcl`, which pins the exact provider build (6.75.0) with
  checksums for Linux, macOS and Windows. To move to a newer provider, run
  `terraform init -upgrade`, then `terraform providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_arm64 -platform=darwin_amd64 -platform=windows_amd64`,
  and commit the lock file.
* Python >= 3.10 with `pip`, `zip` and `rsync` for `scripts/package_lambdas.sh`.
* Credentials for each account in the standard AWS chain.
* Amazon Connect available in the Region and instance quota (one instance per stack that creates one).
* A CloudTrail trail that records management events in the source account, or `create_cloudtrail = true`.

## Deploy

```bash
# 0. Package once (Linux wheels for the Lambda architecture)
PYTHON=python3.12 infra/scripts/package_lambdas.sh arm64

# 1. Source stack
cd infra/source
cp terraform.tfvars.example terraform.tfvars          # edit
terraform init && terraform test && terraform apply

# 2. Destination stack (repeat per environment, with that environment's credentials)
cd ../destination
cp terraform.tfvars.example terraform.tfvars          # edit
terraform init && terraform test && terraform apply
terraform output promotion_settings                   # -> pipeline `environments` entry
terraform output promotion_trusted_role_arns          # the exact pipeline role this environment trusts

# 3. Pipeline stack (pipeline model only)
cd ../pipeline
cp terraform.tfvars.example terraform.tfvars          # edit
terraform init && terraform test && terraform apply
terraform output approver_policy_arns                 # attach to the people who approve promotions
```

`terraform test` runs offline against a mocked provider: no credentials, nothing created.
Use a separate remote state per stack and environment (`backend.tf.example` in each stack).

Every address in `alarm_emails` and `notification_emails` receives a confirmation email from Amazon
SNS. Nothing is delivered to an address until its owner confirms the subscription.

### Key variables

All variables are documented in each stack's `variables.tf`; the `terraform.tfvars.example`
files show a working set.

**source**

| Variable | Default | Purpose |
|---|---|---|
| `aws_region`, `name_prefix`, `source_env` | - | Region, naming prefix, environment name (exporter `INFRA_ENV`) |
| `create_connect_instance` / `source_connect_instance_id` | `true` / `null` | create the instance, or use an existing one |
| `connect_instance_alias_suffix` | `""` | makes the globally unique instance alias unique |
| `enable_codecommit`, `repo_name`, `repo_create`, `repo_branch` | `false`, `<prefix>-flows`, `true`, `main` | exporter commits every export to CodeCommit |
| `bitbucket` | `{ enabled = false }` | exporter also pushes to Bitbucket (secret created empty) |
| `create_cloudtrail` | `false` | create a management-events trail if the account has none |
| `destination_environments` | `{}` | direct-read model: `target_env => account ID`. One exact importer role per environment: read-only on the exports, read/write on its own mapping document. Every listed role is denied writes and deletes |
| `destination_name_prefix` | `null` (= `name_prefix`) | the destination stacks' `name_prefix`, used in the importer role names |
| `destination_account_ids` | `[]` | **deprecated**: read-only grant to `<prefix>-*-flow-importer-role` of each account. Use `destination_environments` |
| `export_prefix`, `archive_root` | `connect-exports`, `archive` | exporter `S3_PREFIX` and `ARCHIVE_ROOT`; must equal the destination stack's |
| `strict_arn_substitution`, `mirror_deletions`, `bulk_trigger_names` | `true`, `true`, `rd-*-bulk` | exporter behaviour |
| `archive_superseded_exports` | `true` | after each export, move older exports of the same resource under `<archive_root>/superseded/`. `false` also removes the exporter's list, read, delete and archive-write S3 permissions |
| `git_publish_required` | `true` | a failed Git publish fails the invocation after the S3 write: Lambda retries it, then the DLQ keeps it and the `GitPublishFailures` alarm fires |
| `bulk_export_continuation` | `true` | a bulk export near the Lambda timeout re-invokes the exporter to finish. Grants the exporter `lambda:InvokeFunction` on itself |
| `reconcile_schedule_expression` | `rate(1 day)` | EventBridge schedule for a bulk export of modules, views and flows, which repairs S3 and Git after missed or failed change events. `null` disables it |
| `metrics_namespace` | `ConnectFlowPromotion` | namespace of the exporter's EMF metrics and of the metric alarms |
| `enable_alarms`, `alarm_topic_arn`, `alarm_emails` | `true`, `null`, `[]` | see [Alarms](#alarms) |

**destination**

| Variable | Default | Purpose |
|---|---|---|
| `aws_region`, `name_prefix`, `source_env`, `target_env` | - | `source_env` must equal the source stack's |
| `create_connect_instance` / `target_connect_instance_id` | `true` / `null` | the instance the importer writes (bound to the importer as `TARGET_INSTANCE_ID`) |
| `create_import_bucket`, `pipeline_account_ids` | `false`, `[]` | pipeline model: own import bucket and promotion role. With `pipeline_account_ids` set, the plan fails unless `enable_s3_import_trigger = false` and `import_schedule_expression = null` |
| `pipeline_role_name` | `null` (= `<prefix>-<target_env>-promote-codebuild`) | the role, matched by exact ARN in each pipeline account, that may assume the promotion role |
| `plan_retention_days` | `7` | the import bucket expires the Plan stage's deliveries under `plans/` after this many days |
| `export_bucket_name` / `source_account_id`, `source_region`, `source_name_prefix` | derived | direct-read model: where the source bucket is |
| `export_prefix`, `archive_root` | `connect-exports`, `archive` | must equal the source stack's |
| `mapping_storage` | `parameter_store` | override store: `parameter_store`, `dynamodb`, `s3`, `connect_data_table` |
| `mapping_table_name` | `null` (= `<prefix>-<target_env>-flow-mappings`) | DynamoDB mapping table (`mapping_storage = dynamodb`) |
| `import_notification_topic_name` | `null` (= `<prefix>-<target_env>-import-notifications`) | import notification topic |
| `notification_emails` | `[]` | subscribers of the import notification topic |
| `enable_s3_import_trigger`, `import_schedule_expression` | `false`, `null` | automatic imports |
| `archive_after_import` | `null` (= `create_import_bucket`) | importer `ARCHIVE_AFTER_IMPORT`: move each imported object and every older version of it under `archive_root`. `true` grants delete on the export prefix and write on `archive_root` |
| `rollback_on_failure` | `true` | importer `ROLLBACK_ON_FAILURE`: default for API imports that do not set `rollback_on_failure`. Batch and S3-triggered imports never roll back |
| `preflight` | `true` | importer `PREFLIGHT`: an API import plans the whole set first and changes nothing when a reference cannot be resolved |
| `create_version_before_update` | `true` | importer `CREATE_VERSION_BEFORE_UPDATE`: publish a Connect version of an existing flow, module or view before overwriting it. Grants the `Create*Version` actions |
| `release_alias_name` | `""` (off) | importer `RELEASE_ALIAS_NAME`: after an import without failures, point this alias of every imported flow and module at a new version. Grants the version and alias actions |
| `import_unpublished` | `false` | importer `IMPORT_UNPUBLISHED`: also import templates whose source status is `SAVED` |
| `allowed_override_accounts` | `[]` | importer `ALLOWED_OVERRIDE_ACCOUNTS`: accounts, besides this one, that override ARNs may name |
| `force_import_with_dummies`, `strict_no_random_substitution` | `false`, `true` | importer strictness |
| `metrics_namespace` | `ConnectFlowPromotion` | namespace of the importer's EMF metrics and of the metric alarms |
| `enable_alarms`, `alarm_topic_arn`, `alarm_emails` | `true`, `null`, `[]` | see [Alarms](#alarms) |
| `source_connect_instance_id` | `null` | optional: plan fails if it equals the target (loop guard) |

**pipeline**

| Variable | Default | Purpose |
|---|---|---|
| `aws_region`, `name_prefix`, `source_env` | - | |
| `repository_name`, `repository_branch` | -, `main` | the source stack's `repo_name` |
| `environments` | - | map `env => { account_id, region, require_approval = true, require_distinct_approver = false, promote_after = null, allow_unpublished = false, ... }`; one pipeline per entry. Import bucket, importer name and promotion role are derived and can be overridden per entry. See [Promotion pipeline](#promotion-pipeline) |
| `deletion_protection` | `true` | deletion protection on the promotions table |
| `approval_notification_topic_arn` | `null` | SNS topic notified when an approval waits |
| `create_kms_key`, `kms_deletion_window_days` | `true`, `30` | customer-managed key (rotation on) for build logs, CodeBuild, the artifact store/bucket and the promotions table, unless `kms_key_arn` is set; `false` = AWS-managed keys |

Common to all stacks: `allowed_account_ids` (guard against the wrong account), `tags`,
`permissions_boundary_arn`, `log_retention_days`, `force_destroy_buckets`, `kms_key_arn`; source and
destination also `vpc_subnet_ids`, `vpc_security_group_ids`, `https_proxy`.

### Key outputs

| Stack | Output | Use |
|---|---|---|
| source | `export_bucket`, `destination_stack_inputs` | values for a direct-read destination stack |
| source | `repo_name`, `repo_clone_url_grc` | the pipeline stack's `repository_name`; clone URL |
| source | `alarm_topic_arn`, `reconcile_rule_name` | where the exporter alarms go; the reconciliation rule (`null` when disabled) |
| destination | `promotion_settings` | this environment's entry in the pipeline stack's `environments` |
| destination | `promotion_role_arn`, `promotion_trusted_role_arns` | the role the pipeline assumes, and the exact pipeline role ARNs it trusts |
| destination | `importer_function_name`, `import_bucket`, `import_notification_topic_arn`, `alarm_topic_arn`, `batch_import_test_payload` | invoking and observing the importer |
| pipeline | `pipelines`, `codebuild_role_arns` | pipeline name and build role per environment |
| pipeline | `approver_policy_arns` | managed policy per environment with an Approve stage; attach it to that environment's approvers |
| pipeline | `promotions_table` | the record the `promote_after` order gates read |
| pipeline | `start_command_examples`, `release_command_examples` | `start-pipeline-execution` commands with `RESOURCES`, or with `RELEASE` and a pinned commit |

### Where the target Connect instance is defined

The pipeline selects an **environment** (account, Region, import bucket, importer function,
promotion role). The **Connect instance** is bound to that environment's importer by its
destination stack (`TARGET_INSTANCE_ID`), and the importer's IAM policy is scoped to that one
instance. A pipeline therefore cannot write to any other instance.

### Settings that must match across stacks

`source_env`, `export_prefix` and `archive_root` (source and destination), `name_prefix` (or the
per-environment `name_prefix` in the pipeline), and `repository_name` (pipeline) = `repo_name` (source).
The destination's `pipeline_role_name` must name the pipeline's CodeBuild role for that environment
(the default matches the pipeline stack), and the source's `destination_name_prefix` must equal the
destination stacks' `name_prefix`.

## Promotion pipeline

Each entry in `environments` becomes a pipeline `<prefix>-promote-<env>` with four stages. Plan and
Promote run the same CodeBuild project; `PROMOTE_MODE` is `plan` or `apply`.

```
Source (CodeCommit) --> Plan (read-only) --> [Approve] --> Promote
```

| Stage | What it does |
|---|---|
| Source | Reads the branch HEAD, or the commit pinned with `--source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<sha>`. No automatic trigger (`PollForSourceChanges = false`). |
| Plan | Checks the order gate, delivers the selection under `plans/<execution id>/connect-exports/...` in the import bucket, and invokes the importer with `mode: plan` and the exact keys. Prints the plan and exports `PLAN_SUMMARY` and `PLAN_URL` (namespace `PlanVariables`). Fails on an unresolved reference or a failed order gate. Nothing changes in Connect. |
| Approve | Only with `require_approval` (default `true`). The approval shows the environment, account, Region, commit, `ATOMIC` and the plan summary (`CustomData`), and links to the Plan build log (`ExternalEntityLink`). |
| Promote | Checks the order gate and, with `require_distinct_approver`, the approver. Delivers the selection under `connect-exports/...`, invokes the importer with `mode: apply` and `rollback_on_failure` = `ATOMIC`, then records every template in the promotions table. |

Pipeline variables (`RESOURCES`, `RELEASE`, `CHANGE_ID`, `DRY_RUN`, `INCLUDE_DEPENDENCIES`, `ATOMIC`),
release manifests and the build's failure rules are described in the
[promotion guide](../docs/promotion-guide.md#2b-promoting-through-a-pipeline-recommended-for-separate-environments).

| Control | Setting | Behaviour |
|---|---|---|
| Promotions table | always (`<prefix>-promotions`, DynamoDB on demand, PITR, `deletion_protection`) | One item per environment (partition key `environment`) and resource (sort key `<resource_type>#<name>`): `sha256` of the Git document, `commit_id`, `change_id`, `execution_id`, `approved_by`, `promoted_at`. Each build role may write only its own environment's items. |
| Order gate | `promote_after = "<env>"` | Every selected template must already have been promoted to `<env>` with the same SHA-256 (`connect_template.document_sha256`). Pin the execution to the commit that environment got. The build role may read only that environment's items. |
| Distinct approver | `require_distinct_approver = true` (needs `require_approval`) | The Promote build fails unless the principal that approved differs from the one that started the execution. |
| Approver policy | output `approver_policy_arns` (`<prefix>-<env>-promotion-approver`) | `codepipeline:PutApprovalResult` on that pipeline's `Approve/Approve` action only, plus reading the pipeline, its executions, the Plan build and its log. |
| Unpublished templates | `allow_unpublished = false` | `promote.py` refuses templates with `status: SAVED`. Set `true` together with the importer's `import_unpublished`. |
| Audit identity | always | `promote.py` assumes the promotion role with `SourceIdentity` `pipeline-<execution id>` (or `manual-<caller>` outside the pipeline). CloudTrail in the target account records it on every call of the session. |

The buildspec embeds `promote.py` and `lambdas/shared/connect_template.py` (base64 of gzip), so the
content of the export repository can never change the promotion logic. The embedded buildspec is
about 18,500 characters; a plan-time check fails above 20,000.

**Known limit.** Anyone allowed to call `codebuild:StartBuild` on a promote project can override its
environment variables and run an apply without the pipeline's approval. Deny `codebuild:StartBuild`
on the `<prefix>-promote-*` projects to people, with an SCP or a permissions boundary; the pipeline
role is the only principal that needs it.

### Alarms

With `enable_alarms = true` (default) each Lambda function gets these alarms. Each fires when the
5-minute value is above 0 and treats missing data as OK, so an idle function does not alarm.

| Alarm | Metric |
|---|---|
| `<function>-errors` | `AWS/Lambda` `Errors` (unhandled error or timeout) |
| `<function>-dlq-messages` | `AWS/SQS` `ApproximateNumberOfMessagesVisible` of `<function>-dlq` |
| `<function>-<Metric>` | EMF metric in `metrics_namespace`, dimension `Function` = the function name. Exporter: `ExportFailures`, `GitPublishFailures`, `BulkExportIncomplete`. Importer: `ResourcesFailed`, `ResourcesRolledBack`, `LeftoverStubs` |

The functions also emit metrics without alarms: exporter `ResourcesExported`; importer
`ResourcesImported`, `ResourcesUnchanged`, `UnresolvedReferences`. `BulkExportIncomplete` is reported
only when an incomplete bulk export could not schedule its continuation. The importer emits its
metrics once per apply invocation; plans emit none.

All alarms of a stack notify one topic: `<prefix>-<env>-alarms`, created by the
[`alarm_topic`](modules/alarm_topic) module, or your own topic in `alarm_topic_arn` (its policy must
let `cloudwatch.amazonaws.com` publish). The created topic is encrypted with a customer-managed key
the module creates, unless you set `kms_key_arn`. CloudWatch cannot publish to a topic encrypted with
the AWS-managed `aws/sns` key, so the alarms would fail without a message. With your own
`kms_key_arn`, its key policy must allow `cloudwatch.amazonaws.com` `kms:Decrypt` and
`kms:GenerateDataKey*`. Only alarms whose names start with `<prefix>-<env>-` may publish to the
created topic or use the created key. `alarm_emails` subscribes addresses to the created topic and
is not allowed together with `alarm_topic_arn`.

Test the path after deploying:

```bash
aws cloudwatch set-alarm-state --alarm-name <prefix>-<env>-flow-exporter-errors \
  --state-value ALARM --state-reason test
```

## Notes and decisions

* **Loop prevention.** The export rule matches only the source instance and ignores rejected API
  calls. The destination plan fails if `source_env == target_env` or if `source_connect_instance_id`
  equals the target.
* **One S3 notification per bucket.** S3 allows a single notification configuration per bucket;
  only the destination's `enable_s3_import_trigger` sets one, and only on a bucket in its own
  account and Region (checked at plan time).
* **Encryption.** S3 uses SSE-S3 because both Lambdas and `promote.py` send `ServerSideEncryption=AES256`.
  With `kms_key_arn`, the key policy must allow `logs.<region>.amazonaws.com`, `sns.amazonaws.com`,
  SQS and Lambda in the account, and `cloudwatch.amazonaws.com` for the alarm topic. The pipeline
  stack creates its own key (`create_kms_key`) for the build logs, the CodeBuild project, the artifact
  store/bucket and the promotions table (SSE-KMS); with your own `kms_key_arn` instead, its key policy
  must allow `logs.<region>.amazonaws.com`. Either way the stack grants the build and pipeline roles
  `kms:Decrypt` and `kms:GenerateDataKey` on the key. Without `kms_key_arn`, the source and destination
  stacks each create one key for their alarm topic (unless `enable_alarms = false` or
  `alarm_topic_arn` is set).
* **Log retention.** CloudWatch log groups keep logs for 365 days by default (`log_retention_days`).
* **Concurrency.** Both functions default to reserved concurrency 1 (serialised Git commits; no
  two imports racing on one instance). Pipelines run in `QUEUED` mode. When the importer is busy,
  `promote.py` retries `TooManyRequestsException` with backoff for about 10 minutes. The importer has
  no asynchronous retries (a failed import already reports per resource); the exporter keeps Lambda's
  default of 2, then the DLQ. The CodeBuild timeout is 120 minutes.
* **Archives.** The exporter moves older exports of a resource to
  `<archive_root>/superseded/YYYY/MM/DD/<key>` after each write (at most 100 per export). An importer
  with `ARCHIVE_AFTER_IMPORT` moves each imported object to `<archive_root>/imported/YYYY/MM/DD/<key>`
  and every older version of the same resource to `<archive_root>/superseded/...`; newer versions are
  never touched. Archived objects expire after `archive_expiration_days` (default 90); plan
  deliveries under `plans/` expire after `plan_retention_days` (default 7).
* **Reconciliation.** The `<prefix>-<source_env>-reconcile` rule sends
  `{"action": "bulk_export", "resource_types": ["contact_flow_module", "view", "contact_flow"]}` to
  the exporter on `reconcile_schedule_expression`. It re-exports the instance's current state, so S3,
  Git and `manifest.json` converge after a lost or failed change event. Resources whose content did
  not change make no commit. The payload has no `instance_id`; the exporter uses its
  `CONNECT_INSTANCE_ID` environment variable, which the source stack sets to the source instance.
  If you deploy the exporter with other tooling, set it too, or the request is rejected (400,
  `instance_id is required`, see [troubleshooting](../docs/troubleshooting.md#export)).
* **Git.** The Bitbucket secret is created **without a value**; set it out-of-band
  (`aws secretsmanager put-secret-value --secret-id <bitbucket_secret_name> --secret-string file://creds.json`,
  `{"username": "...", "password": "<HTTP access token>"}`). For a Git server behind a private CA,
  add `lambdas/contact-flow-exporter/src/certs/custom-ca-bundle.pem` before packaging (otherwise the
  system trust store is used).
* **IAM.** Beyond create/update/describe on flows, modules and views, the Lambdas list the
  resource types they resolve (queues, prompts, hours, users, task templates, evaluation forms,
  integration associations, bots, ...). Without a `List*` permission that reference type becomes an
  unresolved reference. Optional features add only their own actions: superseded archiving and
  continuation for the exporter; archiving, versions and release aliases for the importer. The
  importer has no Connect delete action. Each Lambda README lists the full policy.
* **Exposure.** Nothing is public: no function URLs or API Gateway, Block Public Access and
  `BucketOwnerEnforced` on every bucket, every resource policy scoped to the account or to exact role
  ARNs, and every bucket, topic and queue policy denying non-TLS access.

## Migration

Changes that affect a deployment of the initial release. The [CHANGELOG](../CHANGELOG.md) lists
every change.

| Change | Effect on an existing deployment | What to do |
|---|---|---|
| Import notification topic and DynamoDB mapping table names include `target_env`: `<prefix>-<target_env>-import-notifications`, `<prefix>-<target_env>-flow-mappings` (was `<prefix>-import-notifications`, `<prefix>-flow-mappings`) | Terraform replaces the topic: email recipients must confirm their subscription again. Replacing the mapping table fails while deletion protection is on; with `deletion_protection = false` the table and the overrides in it are deleted | Keep the old names: `import_notification_topic_name = "<prefix>-import-notifications"` and `mapping_table_name = "<prefix>-flow-mappings"` |
| `destination_account_ids` is deprecated; use `destination_environments` (`target_env => account ID`) | The deprecated grant is now read-only (no archive writes, no mapping document) for any role matching `<prefix>-*-flow-importer-role`, and the plan prints a warning | List each environment in `destination_environments` (set `destination_name_prefix` if the destination uses another `name_prefix`), then remove `destination_account_ids`. A cross-account `mapping_storage = "s3"` needs `destination_environments` |
| Importer `ARCHIVE_AFTER_IMPORT` code default is `false` (was `true`); the destination variable `archive_after_import` defaults to `null`, which means `true` only with `create_import_bucket` | Direct-read importers stop archiving in the source bucket. The exporter's superseded archiving keeps the export prefix small | Nothing in the pipeline model. Set `archive_after_import = true` only when the importer owns the bucket it reads |
| The promotion role trusts exactly `arn:<partition>:iam::<pipeline account>:role/<prefix>-<env>-promote-codebuild` (`aws:PrincipalArn` `StringEquals`; was the pattern `<prefix>-<env>-promote-*`), with `sts:AssumeRole` and `sts:SetSourceIdentity` | A caller with any other role name gets `AccessDenied`. `promote.py` always sets `SourceIdentity`, so the caller also needs `sts:SetSourceIdentity` | Pipeline stack: nothing. Your own CI role, or an environment entry with another `name_prefix`: set `pipeline_role_name` and compare `promotion_trusted_role_arns` with the caller's role ARN |
| Pipeline variable `RESOURCES` defaults to `none`; `RELEASE` (default `none`) is added; exactly one of them must be set. A Plan stage runs before the approval. `ATOMIC` defaults to `true` | Executions that pass `RESOURCES` keep working. Every execution now also runs the Plan build and a read-only importer invocation. A failed import rolls back by default | Scripts that start executions: pass `RESOURCES` or `RELEASE`. Pass `ATOMIC=false` to keep partial results |
| Importer response: `imported` counts created and updated resources only; resources whose content already matched are counted in `unchanged`. A rollback or a failed release also answers 207 | Callers that compared `imported` with the number of requested resources see a smaller number | Count `imported + unchanged`, and treat `failed`, `skipped`, `rolled_back` and `release_failed` as failures (as `promote.py` does) |
| Template schema v2 (`schema_version`, `status`, `references`) | The importer and `promote.py` read schema 1 and 2 and reject newer ones. A template without `status` counts as published | Publish the bulk triggers (`rd-module-bulk`, `rd-view-bulk`, `rd-flow-bulk`) or invoke a `bulk_export` to rewrite the repository in schema 2 |
| AWS provider 6.x (`>= 6.0.0, < 7.0.0`) with committed lock files (was 5.x, lock files ignored) | `terraform init` fails on a working directory initialised with provider 5.x | Run `terraform init -upgrade` in each stack, then review the plan before applying (see the [AWS provider 6.0 upgrade guide](https://registry.terraform.io/providers/hashicorp/aws/latest/docs/guides/version-6-upgrade)) |
| Alarms and the reconciliation schedule are on by default | Each source and destination stack creates an alarm topic, a KMS key and five alarms per function; the source stack runs a daily bulk export | Set `alarm_emails` (and confirm), or `alarm_topic_arn`, or `enable_alarms = false`. Set `reconcile_schedule_expression = null` to disable the schedule |

## Destroy

```bash
cd infra/pipeline    && terraform destroy
cd ../destination    && terraform destroy     # each environment
cd ../source         && terraform destroy
```

Set `force_destroy_buckets = true` (and `deletion_protection = false` in the destination and the
pipeline stack, for the mapping and promotions tables) first in test accounts. A stack that created a
Connect instance deletes it with all its flows, users and claimed numbers. The pipeline key is
deleted after `kms_deletion_window_days` and each alarm topic key after 30 days. Versions and
aliases the importer created stay in an existing target instance.
