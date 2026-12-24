# Security

## Non-production disclaimer

This project is sample code for education and demonstration. It is **not** intended to be
deployed to production without additional review and hardening. Read the recommendations
below and your organisation's security requirements before using it with production
Amazon Connect instances.

## Reporting a vulnerability

If you discover a potential security issue in this project, notify AWS/Amazon Security via the
[vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/).
Please do **not** create a public GitHub issue.

## AWS services used

| Service | Purpose | Stack |
|---|---|---|
| Amazon Connect | Source and target instances; the flows, modules and views being promoted | source, destination (optional instance creation) |
| AWS Lambda | Exporter (source) and importer (destination) functions | source, destination |
| Amazon S3 | Export bucket, optional import bucket, pipeline artifact bucket, optional CloudTrail bucket | all |
| Amazon EventBridge | Routes Connect API events (from CloudTrail) to the exporter; runs the reconciliation bulk export of modules, views and flows on `reconcile_schedule_expression` (default `rate(1 day)`); optional scheduled batch import (`import_schedule_expression`) | source, destination |
| AWS CloudTrail | Optional trail that records the Connect API calls the exporter reacts to | source |
| AWS CodeCommit | Optional Git repository that holds the exported templates and release manifests | source |
| AWS Secrets Manager | Optional Bitbucket credentials (created empty, set out-of-band) | source |
| AWS Systems Manager Parameter Store / Amazon DynamoDB | Name-to-resource mapping overrides for the importer (one of the two) | destination |
| Amazon DynamoDB | Promotions table: what was promoted to each environment, by whom (order gate) | pipeline |
| Amazon SNS | Import result notifications; one alarm topic per source and destination stack | source, destination |
| Amazon SQS | Dead-letter queue per Lambda function | source, destination |
| Amazon CloudWatch | Alarms on Lambda errors, DLQ depth and the Lambdas' EMF metrics | source, destination |
| AWS CodePipeline, AWS CodeBuild | One promotion pipeline per target environment (Source, Plan, Approve, Promote) | pipeline |
| AWS IAM, AWS STS | Execution roles, cross-account promotion role (with `SourceIdentity`), approver policies | all |
| Amazon CloudWatch Logs, AWS X-Ray | Function and build logs, Lambda active tracing | all |
| AWS KMS | Customer-managed key created by the pipeline stack (`create_kms_key`); one key per alarm topic created by the source and destination stacks unless you set `kms_key_arn`; optional key of your own (`kms_key_arn`) in every stack | all |

## Prerequisites and permissions

To deploy the sample you need, in each account:

* permissions to create IAM roles, inline and managed policies, Lambda functions, S3 buckets and
  bucket policies, SNS topics, SQS queues, CloudWatch log groups and alarms, EventBridge rules and
  KMS keys;
* depending on the options you enable: Amazon Connect instances, CodeCommit, CodePipeline,
  CodeBuild, Secrets Manager, Parameter Store or DynamoDB, CloudTrail and KMS key usage;
* Terraform >= 1.6 (`terraform test` needs >= 1.7), Python >= 3.10 and AWS CLI v2.

Use a deployment role scoped to these services, not an administrator role, and attach your
landing zone's permissions boundary with `permissions_boundary_arn`.

## Security design of the sample

| Area | What the sample does |
|---|---|
| Least privilege | The exporter role can only **read** the one source Connect instance, write `connect-exports/*` in its bucket and, for superseded archiving, list, read and delete under `connect-exports/` and write under `<archive_root>/superseded/`. The importer role can only write the one target instance; it has no Connect delete action, and its archive, version and alias permissions exist only when those features are on. Each environment's promotion role can only list its import bucket, write `connect-exports/*` and `plans/*` there, and invoke its importer. |
| Exact-ARN trust | Each promotion role trusts exactly one role per listed pipeline account, `arn:<partition>:iam::<account>:role/<prefix>-<env>-promote-codebuild` (`pipeline_role_name`), matched with `aws:PrincipalArn` `StringEquals`, for `sts:AssumeRole` and `sts:SetSourceIdentity`. A name pattern would let anyone who can create a matching role in that account assume it. Each build role may assume only its own environment's promotion role. |
| Read-only lower environments | With `destination_environments`, the source bucket policy grants each environment's exact importer role read-only access to the exports and read/write on its own mapping document only, and denies every listed role (any account) all writes and deletes under the export prefix and the archive root. A lower environment can never change what a higher one imports. |
| No cross-environment access | The source account holds no access to any target environment. Targets receive templates only through their own promotion role. |
| No secrets in code or state | The optional Bitbucket secret is created **empty** and populated out-of-band. The CodeCommit publisher uses the Lambda's IAM role (no credentials). The demo script generates a random agent password that is never printed or stored. |
| Data in transit | Every bucket, SNS topic and SQS queue policy denies requests without TLS (`aws:SecureTransport`). |
| Git credentials | The Bitbucket URL must be `https://` (validated by the source stack) and TLS is verified by default (system trust store, or a private CA you add as `lambdas/contact-flow-exporter/src/certs/custom-ca-bundle.pem` before packaging, see [infra/README.md](infra/README.md#notes-and-decisions)). The access token is sent only to the configured Bitbucket origin, never to a host a redirect points to, and never logged (only `***@host` URLs are). `ssl_verify = "false"` is a break-glass setting that logs a warning on every call. |
| Data at rest | S3 SSE-S3 by default (the Lambdas and `promote.py` send `ServerSideEncryption=AES256`); the pipeline stack creates a customer-managed key with rotation for its build logs, CodeBuild project, artifact store/bucket and promotions table (SSE-KMS). Each alarm topic is encrypted with a customer-managed key with rotation whose policy admits CloudWatch only for the stack's own alarms. In the source and destination stacks SNS, SQS, CloudWatch Logs, Lambda environment variables, secrets and DynamoDB use AWS-managed keys, or a customer-managed key when you set `kms_key_arn`. |
| Exposure | Nothing is public: no function URLs, no API Gateway, Block Public Access on every bucket, `BucketOwnerEnforced` (ACLs disabled). |
| Change control | Pipelines never start from a push. Every execution runs a read-only Plan against the target first; the manual approval (on by default) shows the environment, commit and plan summary. Optional controls per environment: an order gate (`promote_after`: only templates identical to what another environment received) and a distinct approver (`require_distinct_approver`). The `approver_policy_arns` output gives approvers `codepipeline:PutApprovalResult` on one pipeline's Approve action only. |
| Fixed promotion logic | The buildspec embeds `promote.py` and `connect_template.py`; nothing in the export repository can change what the build runs. |
| Audit | The promotion role session carries `SourceIdentity` `pipeline-<execution id>` (or `manual-<caller>`), recorded on every call in the target account's CloudTrail. The promotions table records per environment and resource the template's SHA-256, commit, change, execution, approver and time. Git commits of single exports carry `Changed-by` (the CloudTrail caller ARN) and `Event-id` trailers; the S3 template records `changed_by`, `source_event_time` and `source_event_id`. `change_id` appears in the importer's results, logs, SNS summary and version descriptions. |
| Importer invocation contract | A request's `bucket` must equal `S3_BUCKET`; keys and prefixes must stay under `connect-exports/` or `plans/` and contain no `..`; `source_env` and `change_id` are validated; at most 500 names or keys. S3 events for other buckets are ignored. `IMPORT_UNPUBLISHED` is an environment variable only, so an invoker cannot import never-published templates. |
| Override scope | A mapping-store override ARN is used only when its partition, Region and account (the target's, or one in `allowed_override_accounts`) and, for Connect, its instance are the target's. Anything else is ignored with a warning. The importer's own flow-ID records (`contact_flow_id`) are checked against live target flows before use. |
| Fail-safe imports | API and pipeline imports plan first (`preflight`) and change nothing when a reference is unresolved; with `rollback_on_failure` a failed run restores what it overwrote. Batch and S3-triggered imports do not roll back. |
| Loop prevention | The export rule is scoped to the source instance and ignores rejected API calls, so imports never trigger exports. |
| Detection | CloudWatch alarms on Lambda errors, DLQ messages, failed exports and Git publishes, incomplete bulk exports, failed and rolled-back imports and leftover stubs notify each stack's alarm topic. |

## Known security considerations

These are deliberate trade-offs of the sample. Each one has a matching production
recommendation in the next section.

| Item | Category | Rationale |
|---|---|---|
| Source and destination stacks use AWS-managed keys and SSE-S3 by default (CKV_AWS_145, CKV_AWS_158) | Security debt | Their keys would need policies for Connect, Lambda, SNS, SQS and cross-account readers, which depend on your deployment model. Both stacks accept `kms_key_arn`. |
| The created pipeline key and alarm topic keys grant `kms:*` to the account root | Security debt | Standard default key policy: key administration stays with the account and use is granted through IAM. The CloudWatch Logs statement is limited to the stack's build log groups; the CloudWatch alarms statement to the stack's own alarm names (`aws:SourceArn`) and account. |
| Anyone with `codebuild:StartBuild` on a promote project can override its environment variables and run an apply without the pipeline's approval | Accepted (CodeBuild behaviour) | The pipeline role needs `StartBuild`, and CodeBuild lets every caller of `StartBuild` override environment variables. The sample grants it to no person; deny it to people with an SCP or permissions boundary. |
| `require_distinct_approver` defaults to `false`; `promote_after` is not set | Security debt | A single person can start and approve a promotion, and any commit can be promoted to any environment. Turn both on for production environments. |
| Cross-account importer grants allow `s3:ListBucket` without an `s3:prefix` condition | Accepted | S3 returns 404 for a missing key only to callers that may list the bucket, and the mapping store treats 404 as "no document yet" (403 fails the import). Listing reveals key names only, never content. |
| `destination_account_ids` (deprecated) grants read-only access to any role named `<prefix>-*-flow-importer-role` in the listed accounts | Security debt | Kept for upgrades; `terraform plan` warns while it is set. Use `destination_environments` (exact role per environment). |
| `FORCE_IMPORT_WITH_DUMMIES=true` lets the preflight pass with unresolved references | Security debt | A troubleshooting switch; off by default. Imported flows then point at dummy resources. |
| No S3 server access logging (CKV_AWS_18) | Security debt | Needs a separate log bucket and policy per account. CloudTrail management events still record who changed the Connect configuration. |
| No Lambda code signing (CKV_AWS_272) | Security debt | Requires an AWS Signer profile and a CI build; the ZIPs are built locally by `package_lambdas.sh`. |
| Lambdas outside a VPC by default; `AWSLambdaVPCAccessExecutionRole` is attached when you set `vpc_subnet_ids` | Security debt | The functions call only AWS APIs (and optionally a Git server). Running in a VPC needs subnets, endpoints or NAT, which depend on your network. The managed policy is the AWS-documented policy for Lambda ENI management. |
| X-Ray statement uses `Resource: "*"` | Accepted (AWS limitation) | `xray:PutTraceSegments` and `xray:PutTelemetryRecords` do not support resource-level permissions (AWS Service Authorization Reference). |
| Broad `except Exception` in best-effort paths (notifications, Git publishing, housekeeping, metrics, per-item bulk loops, rollback and release steps) | Security debt | Each is annotated with the reason (`# noqa: BLE001 - ...`); errors are logged and classified so one failure does not abort a batch. Narrow them to specific exception types if you adapt the code. |
| Optional Bitbucket (third-party Git server) integration | Security debt | Off by default. Uses an HTTP access token from Secrets Manager, HTTPS only, TLS verification on, token never sent to redirect targets. |
| No secret rotation for the Git token (CKV2_AWS_57) | Security debt | Bitbucket tokens are issued by the Git server, not by AWS; rotate them there and update the secret. |
| No cross-region replication (CKV_AWS_144) | Security debt | Templates are also kept in Git; replication is a resilience choice. |
| Deletion protection on the mapping and promotions tables is a variable (`deletion_protection`); buckets are not force-destroyed unless `force_destroy_buckets = true` | Security debt | Lets test accounts be torn down. Keep both at their defaults outside test accounts. |
| Promotion approval can be turned off per environment (`require_approval = false`) | Security debt | Convenient for test environments only. |
| The optional CloudTrail trail is single-Region, without CloudWatch Logs or SNS delivery (KICS 8173d5eb, 17b30f8f, 482b7d26; CKV2_AWS_10) | Security debt | It exists only to feed the exporter's EventBridge rule in the source Region when the account has no trail. Use your organisation trail in production. |

## Production hardening recommendations

| Recommendation | Checkov ID | Where |
|---|---|---|
| Set `kms_key_arn` to a customer-managed key with rotation enabled in the source and destination stacks; switch their S3 buckets to SSE-KMS and update the Lambdas' `ServerSideEncryption` parameter accordingly. Allow `cloudwatch.amazonaws.com` in its key policy for the alarm topic | CKV_AWS_145, CKV_AWS_158, CKV_AWS_147, CKV_AWS_219 | all stacks (`kms_key_arn` covers logs, SNS, SQS, secrets, Lambda environment, DynamoDB and the alarm topic in source/destination, and logs, CodeBuild, the artifact store/bucket and the promotions table in pipeline) |
| Deny `codebuild:StartBuild` and `codebuild:StartBuildBatch` on the `<prefix>-promote-*` projects to every principal except the pipeline roles (SCP or permissions boundary) | - | tooling account |
| Set `require_distinct_approver = true` and `promote_after` for every production environment, and attach `approver_policy_arns` only to that environment's approvers | - | `pipeline` |
| List every direct-read environment in `destination_environments` and remove `destination_account_ids` | - | `source` |
| Keep `pipeline_role_name` at the pipeline stack's role, or set it to exactly one CI role you control | - | `destination` |
| Keep `allowed_override_accounts` empty unless a target must call resources in another account | - | `destination` |
| Keep `import_unpublished = false` and `allow_unpublished = false` | - | destination, pipeline |
| Subscribe `alarm_emails` (and confirm them), or point `alarm_topic_arn` at your monitoring topic | - | source, destination |
| Enable S3 server access logging (or CloudTrail data events) on the export, import and artifact buckets | CKV_AWS_18 | `source/storage.tf`, `destination/import_bucket.tf`, `pipeline/artifacts.tf` |
| Enable Lambda code signing and build the ZIPs in CI | CKV_AWS_272 | `modules/lambda_function` |
| Restrict the administration statement of the pipeline and alarm topic keys to your deployment role instead of the account root | - | `pipeline/kms.tf`, `modules/alarm_topic` |
| Set log retention to your audit requirement (default 365 days) | CKV_AWS_338 | `log_retention_days` |
| Replicate buckets to a second Region if you need regional resilience | CKV_AWS_144 | buckets |
| Add a CodeCommit approval-rule template if people commit to the repository directly (release manifests) | CKV2_AWS_37 | `source/repo.tf` |
| Rotate the Git access token at the Git server and update the secret | CKV2_AWS_57 | `source/secrets.tf` |
| Use your organisation's multi-Region trail instead of the optional one (`create_cloudtrail = false`), or send it to CloudWatch Logs / SNS if you need log search and alarms | CKV2_AWS_10 | `source/triggers.tf` |
| Run the Lambdas in private subnets with VPC endpoints (`vpc_subnet_ids`, `vpc_security_group_ids`) and replace `AWSLambdaVPCAccessExecutionRole` with an inline policy scoped to your subnets and security groups | - | source/destination stacks, `modules/lambda_function` |
| Narrow the broad `except Exception` handlers to the exceptions each path expects | - | `lambdas/*/src` |
| Attach a permissions boundary if your landing zone requires one (`permissions_boundary_arn`) | - | all stacks |
| Use a remote, encrypted, locked Terraform state per stack (`backend.tf.example`) | - | all stacks |
| Keep `deletion_protection = true` and `force_destroy_buckets = false` | - | destination, pipeline, all stacks |
| Keep `STRICT_ARN_SUBSTITUTION=true` and `GIT_PUBLISH_REQUIRED=true` (exporter), `FORCE_IMPORT_WITH_DUMMIES=false`, `PREFLIGHT=true` and `ROLLBACK_ON_FAILURE=true` (importer) | - | defaults |
| Keep the approval gate on for every non-test environment (`require_approval`, default `true`) | - | `pipeline` |

## Static analysis and dependency scanning

The code base is scanned with [Automated Security Helper (ASH)](https://github.com/awslabs/automated-security-helper)
(Bandit, Checkov, Semgrep, detect-secrets), and separately with
[Bandit](https://bandit.readthedocs.io/) (Python), [Checkov](https://www.checkov.io/) (Terraform)
and [pip-audit](https://pypi.org/project/pip-audit/) (known vulnerabilities in the pinned Python
dependencies):

```bash
pip install bandit==1.9.4 checkov==3.4.5 pip-audit==2.10.1   # tested versions; review and update the pins periodically
bandit -r . --ini .bandit                         # 0 findings
checkov -d infra --framework terraform --quiet    # 0 failed; skips are justified inline
(cd lambdas/contact-flow-exporter && pip-audit -r requirements-dev.txt)   # no known vulnerabilities
(cd lambdas/contact-flow-importer && pip-audit -r requirements-dev.txt)   # no known vulnerabilities
```

Bandit `B105` is skipped globally (see `.bandit`): it fires on the word *token*, which here names a
placeholder type, not a credential. Retry jitter uses `secrets.SystemRandom`.

Checkov findings that are deliberate scope decisions for a sample are suppressed **inline** with
the reason (`#checkov:skip=<id>:<reason>`). They are listed in the two tables above.

IaC scanning with KICS was triaged the same way. Verified false positives are disabled per file
with `# kics-scan disable=<id>` and the reason at the top of that file (KICS cannot follow
count-indexed or dynamic `aws_iam_policy_document` references, interpolated ARNs or variables).
Two rules never apply to a workload stack (IAM Access Analyzer, S3 bucket notifications on
SNS/SQS/Lambda) and should be excluded when you scan. The remaining KICS findings (S3 access
logging, the optional trail) are the security debt listed above.

## Dependencies

Every dependency is pinned to an exact version in `requirements*.txt`, and the install commands for the scanning tools and the example script pin their versions too. Re-run `pip-audit` and
update the pins before you deploy, because new advisories are published continuously.

| Dependency | Version | Used by | Notes |
|---|---|---|---|
| boto3 / botocore | 1.43.121 | both Lambdas | AWS SDK; bundled because the Lambda runtime copy lacks some Connect APIs |
| dulwich | 1.2.21 | exporter | Pure-Python Git client for the optional Bitbucket publisher. Dual-licensed `Apache-2.0 OR GPL-2.0-or-later`; this project uses it under Apache-2.0 |
| urllib3 | 2.8.0 | exporter | HTTP client used by dulwich; TLS verification on by default |
| pytest | 9.2.0 | tests only | Not packaged into the Lambdas |
| moto | 5.0.28 | tests only | AWS service mocks; not packaged into the Lambdas |

## Data handled

The Lambdas process Amazon Connect **configuration** (flow, module and view definitions) only.
They do not read contact recordings, transcripts or customer data. Flow content can, however,
contain whatever text authors put in it (prompts, attribute values): treat the export bucket and
repository with the same sensitivity as your Connect configuration. Templates and commits also
record the IAM ARN of the person who changed a resource (`changed_by`, `Changed-by`), and the
promotions table records approver ARNs.

## Resource cleanup

Destroy the stacks in reverse order (see [README.md](README.md#clean-up)):

1. `cd infra/pipeline && terraform destroy`
2. `cd infra/destination && terraform destroy` (once per target environment)
3. `cd infra/source && terraform destroy`

The pipeline stack's KMS key is scheduled for deletion after `kms_deletion_window_days` (default 30), and each alarm topic key after 30 days. Buckets that still hold objects are kept unless `force_destroy_buckets = true`, and the mapping
and promotions tables are kept while `deletion_protection = true`: empty or delete them yourself, or set those
variables in test accounts first. Destroying a stack that **created** a Connect instance deletes
the instance; stacks pointed at an existing instance leave it untouched. Resources created by
the optional example script are listed in
[examples/complex-flow/README.md](examples/complex-flow/README.md#clean-up).
