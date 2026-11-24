# Infrastructure (Terraform)

Three independent Terraform root modules. Each has its own state and can be applied, changed or
destroyed without touching the others. Deploying with other tooling (CDK, CloudFormation, SAM,
your own modules)? The Lambdas and `promote.py` work without these stacks: see
[Using your own infrastructure](../README.md#using-your-own-infrastructure).

![AWS architecture: which stack deploys what, in which account](../docs/images/architecture-aws-services.svg)

*Which stack deploys which services, in which account. More views:
[docs/architecture.md](../docs/architecture.md).*

| Stack | Deploy in | Creates |
|---|---|---|
| [`source/`](source) | the source (authoring) account | source Connect instance (or uses an existing one), export bucket, exporter Lambda, EventBridge rule, optional CloudTrail trail, optional CodeCommit repository, optional Bitbucket secret |
| [`destination/`](destination) | each target account, once per environment | target Connect instance (or existing), importer Lambda, SNS topic, mapping store, optional own import bucket + promotion role, optional schedule / S3 triggers |
| [`pipeline/`](pipeline) | the tooling account (often the source account) | one CodePipeline + CodeBuild per target environment, artifact bucket, build roles |
| [`modules/`](modules) | - | `connect_instance`, `lambda_function` (role, log group, DLQ, async config) |
| [`scripts/`](scripts) | - | `package_lambdas.sh` (builds `build/*.zip`), `promote.py` (the pipeline's promotion step) + tests |

Nothing is hardcoded: account, partition and Region come from the credentials
(`aws_caller_identity`, `aws_partition`, `aws_region`); every name derives from `name_prefix` and the
environment name; globally unique names (buckets, Connect aliases) add the account and Region or a
suffix you choose.

## Deployment models

| Model | When | Source stack | Destination stack | Pipeline |
|---|---|---|---|---|
| **Pipeline** (recommended for separate accounts) | each environment is its own account; promotions are reviewed | `enable_codecommit = true` | `create_import_bucket = true`, `pipeline_account_ids = [<tooling>]` | yes |
| Same account, same Region | quick start, labs | defaults | defaults (reads the source bucket) | no |
| Same account, other Region | | `aws_region = A` | `aws_region = B`, `source_region = A` | no |
| Other account, direct read | no pipeline, but separate accounts | `destination_account_ids = [<dest>]` | `source_account_id`, `source_region` (or `export_bucket_name`) | no |

In the direct-read models the destination reads the **source** bucket (the source bucket policy
admits only roles named `<prefix>-*-flow-importer-role` of the listed accounts). In the pipeline
model nothing in a target environment depends on the source account.

## Prerequisites

* Terraform >= 1.6 (>= 1.7 to run `terraform test`), AWS provider 5.x (pinned in `versions.tf`).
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

# 3. Pipeline stack (pipeline model only)
cd ../pipeline
cp terraform.tfvars.example terraform.tfvars          # edit
terraform init && terraform test && terraform apply
```

`terraform test` runs offline against a mocked provider: no credentials, nothing created.
Use a separate remote state per stack and environment (`backend.tf.example` in each stack).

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
| `destination_account_ids` | `[]` | direct-read model: accounts whose importer may read the bucket |
| `strict_arn_substitution`, `mirror_deletions`, `bulk_trigger_names` | `true`, `true`, `rd-*-bulk` | exporter behaviour |

**destination**

| Variable | Default | Purpose |
|---|---|---|
| `aws_region`, `name_prefix`, `source_env`, `target_env` | - | `source_env` must equal the source stack's |
| `create_connect_instance` / `target_connect_instance_id` | `true` / `null` | the instance the importer writes (bound to the importer as `TARGET_INSTANCE_ID`) |
| `create_import_bucket`, `pipeline_account_ids` | `false`, `[]` | pipeline model: own import bucket and promotion role |
| `export_bucket_name` / `source_account_id`, `source_region`, `source_name_prefix` | derived | direct-read model: where the source bucket is |
| `mapping_storage` | `parameter_store` | override store: `parameter_store`, `dynamodb`, `s3`, `connect_data_table` |
| `enable_s3_import_trigger`, `import_schedule_expression` | `false`, `null` | automatic imports |
| `force_import_with_dummies`, `strict_no_random_substitution` | `false`, `true` | importer strictness |
| `source_connect_instance_id` | `null` | optional: plan fails if it equals the target (loop guard) |

**pipeline**

| Variable | Default | Purpose |
|---|---|---|
| `aws_region`, `name_prefix`, `source_env` | - | |
| `repository_name`, `repository_branch` | -, `main` | the source stack's `repo_name` |
| `environments` | - | map `env => { account_id, region, require_approval = true, ... }`; one pipeline per entry. Import bucket, importer name and promotion role are derived and can be overridden per entry |
| `approval_notification_topic_arn` | `null` | SNS topic notified when an approval waits |
| `create_kms_key`, `kms_deletion_window_days` | `true`, `30` | customer-managed key (rotation on) for build logs, CodeBuild and the artifact store/bucket, unless `kms_key_arn` is set; `false` = AWS-managed keys |

Common to all stacks: `allowed_account_ids` (guard against the wrong account), `tags`,
`permissions_boundary_arn`, `log_retention_days`, `force_destroy_buckets`, `kms_key_arn`; source and
destination also `vpc_subnet_ids`, `vpc_security_group_ids`, `https_proxy`.

### Where the target Connect instance is defined

The pipeline selects an **environment** (account, Region, import bucket, importer function,
promotion role). The **Connect instance** is bound to that environment's importer by its
destination stack (`TARGET_INSTANCE_ID`), and the importer's IAM policy is scoped to that one
instance. A pipeline therefore cannot write to any other instance.

### Settings that must match across stacks

`source_env`, `export_prefix` and `archive_root` (source and destination), `name_prefix` (or the
per-environment `name_prefix` in the pipeline), and `repository_name` (pipeline) = `repo_name` (source).

## Notes and decisions

* **Loop prevention.** The export rule matches only the source instance and ignores rejected API
  calls. The destination plan fails if `source_env == target_env` or if `source_connect_instance_id`
  equals the target.
* **One S3 notification per bucket.** S3 allows a single notification configuration per bucket;
  only the destination's `enable_s3_import_trigger` sets one, and only on a bucket in its own
  account and Region (checked at plan time).
* **Encryption.** S3 uses SSE-S3 because both Lambdas send `ServerSideEncryption=AES256`.
  With `kms_key_arn`, the key policy must allow `logs.<region>.amazonaws.com`, `sns.amazonaws.com`,
  SQS and Lambda in the account. The pipeline stack creates its own key (`create_kms_key`) for the
  build logs, the CodeBuild project and the artifact store/bucket (SSE-KMS); with your own
  `kms_key_arn` instead, its key policy must allow `logs.<region>.amazonaws.com`. Either way the
  stack grants the build and pipeline roles `kms:Decrypt` and `kms:GenerateDataKey` on the key.
* **Log retention.** CloudWatch log groups keep logs for 365 days by default (`log_retention_days`).
* **Concurrency.** Both functions default to reserved concurrency 1 (serialised Git commits; no
  two imports racing on one instance). Pipelines run in `QUEUED` mode.
* **Git.** The Bitbucket secret is created **without a value**; set it out-of-band
  (`aws secretsmanager put-secret-value --secret-id <bitbucket_secret_name> --secret-string file://creds.json`,
  `{"username": "...", "password": "<HTTP access token>"}`). For a Git server behind a private CA,
  add `lambdas/contact-flow-exporter/src/certs/custom-ca-bundle.pem` before packaging (otherwise the
  system trust store is used).
* **IAM.** Beyond create/update/describe on flows, modules and views, the Lambdas list the
  resource types they resolve (queues, prompts, hours, users, task templates, evaluation forms,
  integration associations, bots, ...). Without a `List*` permission that reference type becomes an
  unresolved reference.
* **Exposure.** Nothing is public: no function URLs or API Gateway, Block Public Access and
  `BucketOwnerEnforced` on every bucket, every resource policy scoped to the account (or a named role
  pattern) and denying non-TLS access.

## Destroy

```bash
cd infra/pipeline    && terraform destroy
cd ../destination    && terraform destroy     # each environment
cd ../source         && terraform destroy
```

Set `force_destroy_buckets = true` (and `deletion_protection = false` in the destination) first in
test accounts. A stack that created a Connect instance deletes it with all its flows, users and
claimed numbers.
