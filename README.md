# Amazon Connect flow, module and view promotion

> **Important:** this project is sample code for educational and demonstration purposes.
> It is **not** intended for direct production deployment without additional review and
> hardening. See [SECURITY.md](SECURITY.md) for production recommendations.

Promote Amazon Connect **contact flows, flow modules and views** from one environment to another
(for example `dev` -> `test` -> `prod`), one resource at a time or in bulk, in the same account
or across accounts and Regions.

Connect resources reference each other by environment-specific ARNs and IDs (queues, prompts,
hours of operation, Lambda functions, other flows, modules, views, agents, ...). A flow copied
as-is from one instance into another points at the *source* environment. This sample:

* **exports** every flow, module and view as a **portable template**, replacing each
  environment-specific reference with a name-based placeholder;
* keeps every version in **Git** (AWS CodeCommit and/or Bitbucket) and Amazon S3;
* **imports** templates into a target instance, resolving each placeholder to the target's own
  resource, in dependency order (modules and views before the flows that use them);
* optionally runs promotions through **AWS CodePipeline**, one pipeline per environment, with a
  read-only plan, an approval gate, an explicit list of what to promote, and a rollback when the
  import fails.

What changed in this version: [CHANGELOG.md](CHANGELOG.md).

## Contents

- [How to use this repository](#how-to-use-this-repository)
- [Architecture](#architecture)
- [How it works](#how-it-works)
- [Constraints and limitations](#constraints-and-limitations)
- [Prerequisites](#prerequisites)
- [Repository structure](#repository-structure)
- [Deployment](#deployment)
- [Using your own infrastructure](#using-your-own-infrastructure)
- [Usage](#usage)
- [Testing](#testing)
- [Cost](#cost)
- [Clean up](#clean-up)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [License](#license)

## How to use this repository

![How to use this sample: deploy once, build in dev, promote, check](docs/images/how-to-use.svg)

*The four steps, who does each, and the path from dev to prod
([SVG](docs/images/how-to-use.svg), [PNG](docs/images/how-to-use.png)).*

1. **Deploy once.** Package the Lambdas and apply the Terraform stacks: `source` in the dev
   (authoring) account, `destination` in each target account, and optionally `pipeline`.
   See [Deployment](#deployment).
2. **Build in dev.** Authors work in the dev Connect instance as usual. Every saved or published
   flow, module or view is exported automatically; nobody exports by hand.
3. **Promote.** For each target environment, start its pipeline with the names of what should
   ship (or a release manifest) and a change ID. Read the plan in the approval, then approve.
   Without the pipeline, invoke the importer directly. See [Usage](#usage).
4. **Check.** Read the SNS summary and open the target instance. When a pipeline promotion fails,
   either the preflight stopped it before any write, or (with `ATOMIC=true`, the default) the
   rollback restored the resources it overwrote. Fix the cause and run it again.

Before the first promotion, create the environment resources your flows use (queues, prompts,
hours of operation, Lambda functions, ...) in each target with the same names as in dev.

### Choose a deployment model

| Model | Use it when | Stacks |
|---|---|---|
| [Quick start](#quick-start-one-account-no-pipeline) | You want to try the sample in one account | `source` + `destination` in the same account and Region |
| [Pipeline](#deployment) (recommended) | Each environment is its own account and promotions are reviewed | `source`, one `destination` per environment, `pipeline` |
| Direct read | Separate accounts, but no pipeline | `source` (with `destination_environments`) + `destination`; the importer reads the source bucket across accounts, read-only |
| [Your own infrastructure](#using-your-own-infrastructure) | You deploy with CDK, CloudFormation, AWS SAM, your own Terraform modules or another CI system | The two Lambdas and `promote.py`, wired by your tooling |

Every option, including other Regions: [infra/README.md](infra/README.md#deployment-models).

## Architecture

![AWS architecture: source, tooling and target accounts](docs/images/architecture-aws-services.svg)

*Source, tooling and target accounts with the AWS services each stack deploys
([SVG](docs/images/architecture-aws-services.svg), [PNG](docs/images/architecture-aws-services.png)).*

| Account | Terraform stack | Main services |
|---|---|---|
| **Source** (where flows are authored) | [`infra/source`](infra/source) | Amazon Connect, AWS CloudTrail, Amazon EventBridge (change rule, reconciliation schedule), AWS Lambda (exporter), Amazon S3, AWS CodeCommit, Amazon CloudWatch (alarms), Amazon SNS and AWS KMS (alarm topic), optional AWS Secrets Manager (Bitbucket) |
| **Tooling** (often the source account) | [`infra/pipeline`](infra/pipeline) | AWS CodePipeline, AWS CodeBuild, Amazon S3 (artifacts), Amazon DynamoDB (promotions table), AWS KMS, AWS IAM |
| **Each target environment** | [`infra/destination`](infra/destination) | Amazon Connect, AWS Lambda (importer), Amazon S3 (import bucket), AWS IAM (promotion role), Amazon SNS, AWS Systems Manager Parameter Store / Amazon DynamoDB (mapping overrides), Amazon SQS (DLQs), Amazon CloudWatch (alarms), AWS KMS (alarm topic) |

The images show the core flow. The Mermaid diagrams in [docs/architecture.md](docs/architecture.md)
show the current detail (Plan stage, promotions table, alarm topics, reconciliation schedule), with
the component list and the design notes.

## How it works

![Core export and import flow](docs/images/architecture-core-flow.svg)

*Core export and import flow, without the pipeline
([SVG](docs/images/architecture-core-flow.svg), [PNG](docs/images/architecture-core-flow.png)).
Steps 1-4 and 7 below are this path; steps 5 and 6 are the optional pipeline shown in the
[architecture diagram](#architecture).*

**Export (source account)**

1. An author creates or publishes a flow, module or view in the source Connect instance.
2. CloudTrail records the API call; an EventBridge rule scoped to the **source instance only**
   invokes the exporter (rejected calls are ignored).
3. The exporter reads the resource's current state with Connect's Describe API (never the event's
   request content, so late or repeated events converge) and replaces every reference with a
   placeholder: `arn:...:queue/1a2b...` becomes `${queue_<base64("Sales")>}`. A published resource
   exports its published content; a never-published one exports its saved content with
   `status: SAVED`.
4. The template (schema v2, with a decoded `references` block) is written to S3 (system of record)
   and committed to CodeCommit (`contact-flows/<Name>.json`, `contact-flow-modules/`, `views/`),
   and optionally to Bitbucket, with `Changed-by` and `Event-id` commit trailers. Older exports of
   the same resource move to `archive/superseded/`. A failed Git publish fails the invocation after
   the S3 write, so Lambda retries it and the DLQ and an alarm catch it.
   Publishing a resource named `rd-flow-bulk`, `rd-module-bulk` or `rd-view-bulk` exports all
   resources of that type, writes `manifest.json` and removes files of deleted resources. The
   source stack also schedules a daily reconciliation bulk export that repairs missed events
   ([details](infra/README.md#notes-and-decisions)).

**Promote (tooling account)** - optional

5. You start the environment's pipeline with `RESOURCES` (names, or `ALL`) or `RELEASE` (a release
   manifest in the repository), `CHANGE_ID`, `DRY_RUN`, `INCLUDE_DEPENDENCIES` and `ATOMIC`.
6. The pipeline reads the exact commit (optionally pinned) and runs four stages: **Source**,
   **Plan** (the importer plans against the live target, read-only), **Approve** (the approval shows
   the plan summary) and **Promote**. CodeBuild runs [`promote.py`](infra/scripts/promote.py), which
   checks the order gate and the approver, assumes **that environment's promotion role** with a
   `SourceIdentity` naming the execution, uploads the selected templates to the environment's import
   bucket, invokes its importer and records the promotion in a DynamoDB table.

**Import (each target account)**

7. The importer orders the templates by dependency, creates empty stubs for anything not there
   yet (so circular references resolve), resolves every placeholder by **name** in the target
   (Lambda names have their environment token swapped: `dev01-lookup` -> `test01-lookup`),
   and creates or updates each resource. A resource whose content already matches is left
   `unchanged`. Before an update it publishes a Connect version of the existing resource. It then
   optionally moves a release alias, archives what it imported (only in a bucket it owns) and
   publishes an SNS summary. What is guaranteed on failure depends on how the importer is invoked:
   * **Pipeline and API imports** (`flow_names` or `keys`): a **preflight** plans the whole set
     first; an unresolved reference fails every resource and nothing is changed. With
     `rollback_on_failure` (the pipeline's `ATOMIC`, default `true`), any later failure **rolls back**
     every resource the run overwrote. Resources the run created are kept, and a resource that was
     only saved before cannot be unpublished; see
     [Rollback](docs/promotion-guide.md#rollback).
   * **Batch and S3-triggered imports** have no preflight and do not roll back: resources that
     succeeded stay imported, failed ones stay in S3 for the next run, and stubs of failed resources
     can be left behind (reported as `leftover_stubs`).

Without the pipeline, the importer can read the source bucket directly (same account, or
cross-account through a read-only bucket-policy grant) and be invoked manually, on a schedule or on
every new export. See the [promotion guide](docs/promotion-guide.md).

## Constraints and limitations

| Constraint | Details |
|---|---|
| Environment resources are not promoted | Queues, hours of operation, prompts, Lambda functions, users, routing/security profiles, task templates and Lex bots must already exist in the target **with the same name** (Lambda: same name with the environment token swapped). Values that differ per environment go in the importer's mapping store as overrides. |
| Deletions are not promoted | Deleting a resource in the source removes its file from Git, but the importer never deletes anything in a target. |
| Rollback restores content, not existence | A rollback restores the content of resources the run overwrote. Resources the run created stay (nothing references them after the restore). Connect cannot unpublish, so a resource that was only saved before the run keeps its previous content as published content. Batch and S3-triggered imports never roll back. |
| Release aliases pin entry points only | An alias pins the content of the flow it names. Module calls inside it use `:$LATEST` and transfers use the unqualified flow, so they follow the latest published content. |
| Connect version quota | Version-before-update and release aliases publish a version per changed resource and promotion; versions count against Connect's quotas. |
| One importer run per promotion | A promotion is one synchronous importer invocation, limited by Lambda's 15-minute timeout; `promote.py` waits up to about 10 minutes for a busy importer. `ATOMIC=false` continues pending resources for up to 5 more invocations, without rollback. Split very large promotions into releases. |
| Approval can be bypassed through CodeBuild | Anyone allowed to call `codebuild:StartBuild` on a promote project can override its environment variables and skip the approval. Deny it to people (SCP or permissions boundary); see [SECURITY.md](SECURITY.md#known-security-considerations). |
| CloudTrail required in the source account | EventBridge only receives `AWS API Call via CloudTrail` events when the account has a trail (`create_cloudtrail = true` creates one). |
| S3-event import needs the same account and Region | S3 cannot invoke a Lambda in another account or Region; use the pipeline, a schedule or a manual invocation instead. |
| One Connect instance per stack | Each source/destination stack owns (or points at) one instance. Connect has a per-account, per-Region instance quota. |
| Names are the identity | A resource renamed in Connect is a new resource to the importer (delete + add in Git). Names must be unique per type within an instance. |
| Partially covered reference types | Lex bots, Connect data tables, Amazon Q in Connect (Wisdom), Amazon Bedrock agents, Cases domains, evaluation forms and phone numbers are handled by the code but not exercised by the [example](examples/complex-flow): they need resources a test account does not have. |

The decisions behind these limits are in [docs/architecture.md](docs/architecture.md#design-notes).

## Prerequisites

* An AWS account (or one per environment) with Amazon Connect available in the Region.
* Permissions to create IAM roles and policies, Lambda, Connect, S3, SNS, SQS, CloudWatch Logs and
  alarms, EventBridge, KMS keys and, depending on options, CodeCommit, CodePipeline, CodeBuild,
  Secrets Manager, DynamoDB and CloudTrail.
* [Terraform](https://developer.hashicorp.com/terraform/install) >= 1.6
  (`terraform test` needs >= 1.7 for mocked providers).
* Python >= 3.10 with `pip` (packaging and tests; the Lambdas run on Python 3.12).
* [AWS CLI v2](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
  configured for each account.

## Repository structure

```
.
├── README.md                     this file
├── CHANGELOG.md                  what changed, and how to upgrade
├── SECURITY.md                   security design, scanning, production hardening
├── CONTRIBUTING.md  CODE_OF_CONDUCT.md  LICENSE
├── .bandit                       Bandit configuration
├── docs/
│   ├── architecture.md           components, diagrams, design notes
│   ├── promotion-guide.md        every export / import path, payloads, caveats
│   ├── troubleshooting.md
│   └── images/                   usage and architecture diagrams (SVG + PNG)
├── lambdas/
│   ├── contact-flow-exporter/    exporter Lambda (Python) + tests
│   ├── contact-flow-importer/    importer Lambda (Python) + tests
│   └── shared/                   template contract and EMF metrics, packaged into both + tests
├── infra/                        Terraform (see infra/README.md)
│   ├── source/                   source account stack
│   ├── destination/              one per target environment
│   ├── pipeline/                 optional promotion pipelines
│   ├── modules/                  shared Terraform modules (instance, Lambda, alarm topic)
│   └── scripts/                  package_lambdas.sh, promote.py (+ tests)
└── examples/
    └── complex-flow/             builds a 35-block flow covering 10 reference types
```

## Deployment

Full reference, every variable and the cross-account / cross-Region options:
[infra/README.md](infra/README.md). The steps below deploy the **pipeline model**: a source
environment and one target environment, using CodeCommit and CodePipeline. Upgrading a deployment
of the initial release? Read [Migration](infra/README.md#migration) first.

### 1. Package the Lambdas

```bash
git clone <this repository> && cd sample-amazon-connect-flow-promotion
PYTHON=python3.12 infra/scripts/package_lambdas.sh arm64     # -> infra/build/*.zip
```

### 2. Source stack (source account)

```bash
cd infra/source
cp terraform.tfvars.example terraform.tfvars
#   aws_region, name_prefix, source_env = "dev01", connect_instance_alias_suffix,
#   enable_codecommit = true, create_cloudtrail = true if the account has no trail,
#   alarm_emails = ["team-dl@example.com"]
terraform init && terraform test && terraform apply
terraform output repo_name
```

### 3. Destination stack (each target account)

```bash
cd ../destination
cp terraform.tfvars.example terraform.tfvars
#   aws_region, name_prefix, source_env = "dev01", target_env = "test01",
#   create_import_bucket = true, pipeline_account_ids = ["<tooling account id>"],
#   notification_emails = [...], alarm_emails = [...]
terraform init && terraform test && terraform apply
terraform output promotion_settings          # values for the pipeline stack
```

Create the environment resources your flows reference (queues, hours, prompts, Lambda
functions, ...) in the target instance with the same names as in the source. Each address in
`notification_emails` and `alarm_emails` must confirm the subscription email from Amazon SNS.

### 4. Pipeline stack (tooling account)

```bash
cd ../pipeline
cp terraform.tfvars.example terraform.tfvars
#   repository_name = <repo_name output>,
#   environments = {
#     test01 = { account_id, region, require_approval = false }
#     prod   = { account_id, region, promote_after = "test01", require_distinct_approver = true }
#   }
terraform init && terraform test && terraform apply
terraform output approver_policy_arns         # attach to the people who approve each environment
```

Each entry in `environments` becomes a pipeline (`<prefix>-promote-<env>`). The pipeline knows the
environment's account, Region, import bucket, importer and promotion role; the **Connect instance**
is bound to that environment's importer by its destination stack. The promotion role trusts only
the pipeline's CodeBuild role for that environment, `<prefix>-<env>-promote-codebuild`, by exact ARN.

### Quick start: one account, no pipeline

To try the sample in a single test account, deploy the source and destination stacks with the
example settings (same account and Region; the importer reads the source's export bucket):

```bash
PYTHON=python3.12 infra/scripts/package_lambdas.sh arm64
cd infra/source      && cp terraform.tfvars.example terraform.tfvars && terraform init && terraform apply
cd ../destination    && cp terraform.tfvars.example terraform.tfvars && terraform init && terraform apply
```

Publish a flow in the source instance (`terraform output connect_access_url` in `infra/source`),
then import it by name from `infra/destination`:

```bash
aws lambda invoke --function-name "$(terraform output -raw importer_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"source_env": "dev01", "flow_names": ["Main IVR"]}' out.json && cat out.json
```

`terraform output batch_import_test_payload` prints a payload that imports everything exported.

## Using your own infrastructure

The Terraform in [`infra/`](infra) is one way to deploy the sample, not a requirement. If you
deploy with AWS CDK, AWS CloudFormation, AWS SAM, your own Terraform modules or another CI
system, you can use the two Lambda functions and the promotion script as they are and wire them
with your own tooling. Use the Terraform stacks as the reference for each setting.

| Piece | What it needs | Reference |
|---|---|---|
| Lambda packages | Build both ZIPs with `infra/scripts/package_lambdas.sh arm64` (or `x86_64`); it needs only Python and pip, not Terraform. It copies `lambdas/shared` (`connect_template.py`, `emf_metrics.py`) to the root of both ZIPs. Bundle `boto3` / `botocore` as the script does: the runtime's copy is too old for some Connect APIs. Handler `lambda_handler.handler`, runtime Python 3.12. | [`package_lambdas.sh`](infra/scripts/package_lambdas.sh) |
| Exporter | Environment variables, IAM permissions and trigger. Suggested sizing: 512 MB, 600 s timeout. Set `CONNECT_INSTANCE_ID` if a schedule sends `bulk_export` without `instance_id`. | [exporter README](lambdas/contact-flow-exporter/README.md), [`infra/source`](infra/source) |
| Importer | Environment variables, IAM permissions and triggers. Suggested sizing: 1024 MB, 900 s timeout. | [importer README](lambdas/contact-flow-importer/README.md), [`infra/destination`](infra/destination) |
| Export trigger | An EventBridge rule on `AWS API Call via CloudTrail` events from `aws.connect` for the create, update and publish calls of flows, modules and views, **scoped to the source instance** and ignoring calls with an `errorCode`. Needs a CloudTrail trail in the account. Optionally a schedule that sends `{"action": "bulk_export", ...}`. | [`infra/source/triggers.tf`](infra/source/triggers.tf) |
| Promotion step | [`promote.py`](infra/scripts/promote.py) runs in any CI system (GitLab CI, Jenkins, GitHub Actions, CodeBuild) from a checkout of the export repository, with `lambdas/shared/connect_template.py` next to it. It needs the environment variables listed at the top of the file and permission to assume the target's promotion role with `sts:SetSourceIdentity`; set the destination's `pipeline_role_name` to your CI role's name. The promotions table (`PROMOTIONS_TABLE`) is optional; without it there is no order gate. | [`infra/pipeline`](infra/pipeline), [`infra/destination/promotion.tf`](infra/destination/promotion.tf) |

Keep these settings consistent, whatever tooling you use:

* **Environment names.** The exporter's `INFRA_ENV` must equal the importer's `SOURCE_ENV`.
* **S3 layout.** The importer reads `connect-exports/<folder>/<source_env>/`, so keep the
  exporter's `S3_PREFIX` at its default `connect-exports`. Keep `ARCHIVE_ROOT` equal in both. Set
  the importer's `S3_BUCKET` to the bucket that holds the exports (required for batch and API
  imports; there is no default name). A request's `bucket` must equal it.
* **Mapping store.** Set the importer's `MAPPING_STORAGE` explicitly (the stacks use
  `parameter_store`); the code default is `connect_data_table`. With `s3`, also set
  `MAPPING_S3_BUCKET`.
* **Bucket names.** Use buckets you create and own, with names that include your account ID and
  Region as the stacks do (`<prefix>-exports-<account>-<region>`). Never rely on a guessable name:
  anyone can create a bucket with it first.

Keep these safeguards, which the stacks apply for you:

* Scope the export rule to the **source instance only**, so imports into a target never trigger
  exports. Never point the importer's `TARGET_INSTANCE_ID` at the source instance.
* Set **reserved concurrency 1** on both functions, so Git commits are serialised and two imports
  never race on one instance.
* Grant each function only the actions in its README's IAM section, on its one Connect instance,
  bucket prefix, repository and topic. Keep a shared export bucket read-only for importers and
  leave `ARCHIVE_AFTER_IMPORT` off there.
* Trust the promotion role from **one exact role ARN** per CI account, never a name pattern, and
  deny `codebuild:StartBuild` (or your CI's equivalent) on the promotion job to people.
* Keep `IMPORT_UNPUBLISHED` an environment setting of the importer, not something a caller sends.
* Deny non-TLS requests in the bucket, topic and queue policies, block public access on every
  bucket, give each function a dead-letter queue for failed asynchronous invocations, and alarm on
  its errors, DLQ and EMF metrics.

## Usage

**Export:** create, edit or publish a flow, module or view in the source instance; the template
appears in S3 and in the repository within about a minute. Publish `rd-flow-bulk`,
`rd-module-bulk` or `rd-view-bulk` to export everything of that type.

**Promote** a selection to an environment:

```bash
aws codepipeline start-pipeline-execution --name connect-flows-promote-test01 \
  --variables name=RESOURCES,value='Main IVR' \
              name=CHANGE_ID,value=CHG0001 \
              name=INCLUDE_DEPENDENCIES,value=true
```

**Promote a release** (a manifest `releases/<name>.json` in the export repository) at the exact
commit another environment got:

```bash
aws codepipeline start-pipeline-execution --name connect-flows-promote-prod \
  --source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<commit sha> \
  --variables name=RELEASE,value=spring-release
```

Set exactly one of `RESOURCES` and `RELEASE`. The Plan stage shows what would be created, updated
or left unchanged; the approval shows that summary and links to the plan. Approve the execution in
the console (or `aws codepipeline put-approval-result`). Set `DRY_RUN=true` to list the selection,
including the dependencies found, without contacting the target. `ATOMIC=true` (default) rolls back
the whole run on any failure. Every variable and the release manifest format:
[promotion guide](docs/promotion-guide.md#2b-promoting-through-a-pipeline-recommended-for-separate-environments).

**Import without the pipeline** (importer invoked directly):

```json
{"source_env": "dev01", "flow_names": ["Main IVR", "Greeting module"], "change_id": "CHG0001"}
{"source_env": "dev01", "flow_names": ["Main IVR"], "mode": "plan"}
{"action": "batch_import", "source_env": "dev01", "max_flows": 100}
```

The response body counts `imported` (created or updated), `unchanged`, `failed`, `skipped` and
`rolled_back`, with one row per resource in `results`. HTTP 207 means something failed, was skipped
or rolled back, or a release alias did not move. Every trigger, request field and response field:
[docs/promotion-guide.md](docs/promotion-guide.md#2-import-destination-side).

**Check the result:**

* **SNS summary.** Set `notification_emails` in the destination stack to receive an email per
  import listing what was imported, unchanged and failed (with the reason), the preflight, the
  rollback and the release. Plans send nothing.
* **Alarms.** Set `alarm_emails` in the source and destination stacks. Lambda errors, DLQ messages
  and failure metrics (failed exports, failed Git publishes, failed or rolled-back imports, leftover
  stubs) notify `<prefix>-<env>-alarms`. See [infra/README.md](infra/README.md#alarms).
* **Target instance.** Open the flow in the target Connect instance. Its queues, prompts, Lambda
  functions and other references point at the target environment's own resources.
* **Cutover with an alias.** With `release_alias_name` set, each clean import moves that alias of
  every imported flow and module to a new version. Point phone numbers, queues and quick connects at
  the alias (`<flow-id>:<alias-id>`), and a release or its rollback is one alias update per flow.
  See [Release aliases](docs/promotion-guide.md#release-aliases).
* **On failure** the build log and the importer's log group
  `/aws/lambda/<prefix>-<env>-flow-importer` show each resource's reason. Delivered templates stay
  in the import bucket for a retry; see [Troubleshooting](#troubleshooting).

## Testing

```bash
# Lambda unit tests (no AWS access needed)
cd lambdas/contact-flow-exporter && pip install -r requirements-dev.txt && python -m pytest -q
cd ../contact-flow-importer      && pip install -r requirements-dev.txt && python -m pytest -q
cd ../shared                     && python -m pytest -q
cd ../../infra/scripts && python -m pytest -q test_promote.py

# Terraform: validate and offline tests with a mocked provider (no credentials)
for s in source destination pipeline; do (cd infra/$s && terraform init -backend=false && terraform validate && terraform test); done

# The importer suite includes the cross-component contract test (src/tests/test_contract.py): the
# exporter's golden Git document is promoted with the real promote.py plan and apply functions
# into the importer handler. After a deliberate template change, regenerate the golden document:
#   cd lambdas/contact-flow-exporter && UPDATE_CONTRACT_FIXTURES=1 python -m pytest -q src/tests/test_contract_fixture.py

# Static analysis and dependency audit
pip install bandit==1.9.4 checkov==3.4.5 pip-audit==2.10.1   # tested versions; review and update the pins periodically
bandit -r . --ini .bandit
checkov -d infra --framework terraform --quiet
(cd lambdas/contact-flow-exporter && pip-audit -r requirements-dev.txt)
(cd lambdas/contact-flow-importer && pip-audit -r requirements-dev.txt)
```

The GitHub Actions workflow [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs all of the
above on every pull request with Python 3.12 (the Lambda runtime), builds both Lambda ZIPs and checks
their contents, and runs `terraform init -lockfile=readonly`, so a change that needs a different
provider build must update the lock file. It uses no AWS credentials.

End-to-end: [`examples/complex-flow`](examples/complex-flow) builds one flow with 35 blocks that
references a module, a Lambda function, four typed flows (event hooks), hours of operation, a
prompt, queues, an agent, a task template and two views, then you promote it with
`INCLUDE_DEPENDENCIES=true` and check that every reference points at the target environment.

## Cost

Everything is serverless and billed per use; there is no hourly charge for idle infrastructure
apart from small storage costs and monthly key and alarm charges. You pay for:

* **Amazon Connect** - usage only (minutes, messages, tasks); claimed phone numbers have a
  daily charge. Testing with the console and API calls incurs no usage charges. The versions the
  importer publishes count against Connect's quotas.
* **AWS Lambda, Amazon S3, Amazon SNS, Amazon SQS, CloudWatch Logs, Parameter Store** -
  requests and storage; usually within the free tier for a sample.
* **AWS CodePipeline** (V2, per action-minute), **AWS CodeBuild** (per build-minute; Plan and
  Promote are two builds per promotion) and **AWS CodeCommit** (per active user) when the pipeline
  model is deployed.
* **Amazon DynamoDB** - the pipeline stack's promotions table (on-demand requests, storage and
  point-in-time recovery), and the mapping table when `mapping_storage = "dynamodb"`.
* **AWS KMS** - the pipeline stack's customer-managed key, and one key per source and destination
  stack for its alarm topic (about USD 1 per key per month, plus requests). Set
  `create_kms_key = false` in the pipeline stack to use AWS-managed keys; set `kms_key_arn` or
  `alarm_topic_arn` to avoid the alarm topic keys.
* **Amazon CloudWatch alarms** - five per Lambda function when `enable_alarms = true` (default),
  billed per alarm per month.
* **CloudWatch Logs** - logs are kept for 365 days by default (`log_retention_days`).
* **AWS CloudTrail** - the first copy of management events is free; an extra trail
  (`create_cloudtrail = true`) adds S3 storage.

Use the [AWS Pricing Calculator](https://calculator.aws/) for an estimate in your Region.

## Clean up

Destroy in reverse order. Each stack can be destroyed independently.

```bash
cd infra/pipeline    && terraform destroy
cd ../destination    && terraform destroy     # once per target environment
cd ../source         && terraform destroy
```

Set `force_destroy_buckets = true` (and `deletion_protection = false` in the destination and
pipeline stacks, for the mapping and promotions tables) first in test accounts so non-empty buckets
and protected tables can be removed. KMS keys are scheduled for deletion, not deleted at once: the
pipeline key after `kms_deletion_window_days` (default 30), each alarm topic key after 30 days.
Destroying a stack that **created** a Connect instance deletes the instance with all its flows,
users and claimed numbers; stacks pointed at an existing instance leave it untouched, including the
versions and aliases the importer created. If you ran the example, also remove the resources listed
in [examples/complex-flow/README.md](examples/complex-flow/README.md#clean-up).

## Troubleshooting

See [docs/troubleshooting.md](docs/troubleshooting.md). Quick checks:

| Symptom | Likely cause |
|---|---|
| Nothing exported after saving a flow | No CloudTrail trail in the source account, or the event came from another instance |
| Export fails with `unresolved` | Strict mode: a referenced resource could not be named (missing `List*` permission or a deleted resource) |
| Import fails with `unresolved reference(s): ['lambda:...']` | The environment resource does not exist in the target (or is not associated with the instance) |
| Plan fails, or every resource fails with `preflight: unresolved reference(s)` | Same cause; nothing was changed in the target |
| Pipeline build fails `not found in the repository` | Names are matched exactly as shown in Connect |
| Pipeline build fails `order gate` | The template differs from what the `promote_after` environment got: pin the same commit |
| `AccessDenied` on `sts:AssumeRole` in the build | The pipeline account is not in the destination's `pipeline_account_ids`, or the CodeBuild role name differs from `pipeline_role_name` (compare `promotion_trusted_role_arns` with `codebuild_role_arns`) |
| No alarm email | The subscription was not confirmed, or your `kms_key_arn` does not allow `cloudwatch.amazonaws.com` |

## Security

See [SECURITY.md](SECURITY.md) for the security design, scan results and production hardening
recommendations, and [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for how to report
a security issue.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
