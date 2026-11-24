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
| Amazon EventBridge | Routes Connect API events (from CloudTrail) and scheduled bulk exports to the exporter | source |
| AWS CloudTrail | Optional trail that records the Connect API calls the exporter reacts to | source |
| AWS CodeCommit | Optional Git repository that holds the exported templates | source |
| AWS Secrets Manager | Optional Bitbucket credentials (created empty, set out-of-band) | source |
| AWS Systems Manager Parameter Store / Amazon DynamoDB | Name-to-resource mapping overrides for the importer (one of the two) | destination |
| Amazon SNS | Import result notifications | destination |
| Amazon SQS | Dead-letter queue per Lambda function | source, destination |
| AWS CodePipeline, AWS CodeBuild | One promotion pipeline per target environment | pipeline |
| AWS IAM, AWS STS | Execution roles, cross-account promotion role | all |
| Amazon CloudWatch Logs, AWS X-Ray | Function and build logs, Lambda active tracing | all |
| AWS KMS | Customer-managed key created by the pipeline stack (`create_kms_key`); optional key of your own (`kms_key_arn`) in every stack | all |

## Prerequisites and permissions

To deploy the sample you need, in each account:

* permissions to create IAM roles and inline policies, Lambda functions, S3 buckets and bucket
  policies, SNS topics, SQS queues, CloudWatch log groups and EventBridge rules;
* depending on the options you enable: Amazon Connect instances, CodeCommit, CodePipeline,
  CodeBuild, Secrets Manager, Parameter Store or DynamoDB, CloudTrail and KMS key usage;
* Terraform >= 1.6 (`terraform test` needs >= 1.7), Python >= 3.10 and AWS CLI v2.

Use a deployment role scoped to these services, not an administrator role, and attach your
landing zone's permissions boundary with `permissions_boundary_arn`.

## Security design of the sample

| Area | What the sample does |
|---|---|
| Least privilege | The exporter role can only **read** the one source Connect instance and write `connect-exports/*` in its bucket. The importer role can only write the one target instance. Each environment's promotion role can only write its import bucket and invoke its importer; it can be assumed only by roles named `<prefix>-<env>-promote-*` in the listed pipeline account(s). |
| No cross-environment access | The source account holds no access to any target environment. Targets receive templates only through their own promotion role. |
| No secrets in code or state | The optional Bitbucket secret is created **empty** and populated out-of-band. The CodeCommit publisher uses the Lambda's IAM role (no credentials). The demo script generates a random agent password that is never printed or stored. |
| Data in transit | Every bucket, SNS topic and SQS queue policy denies requests without TLS (`aws:SecureTransport`). |
| Git credentials | The Bitbucket URL must be `https://` (validated by the source stack) and TLS is verified by default (system trust store, or a private CA you add as `lambdas/contact-flow-exporter/src/certs/custom-ca-bundle.pem` before packaging, see [infra/README.md](infra/README.md#notes-and-decisions)). The access token is sent only to the configured Bitbucket origin, never to a host a redirect points to, and never logged (only `***@host` URLs are). `ssl_verify = "false"` is a break-glass setting that logs a warning on every call. |
| Data at rest | S3 SSE-S3 by default (the Lambdas send `ServerSideEncryption=AES256`); the pipeline stack creates a customer-managed key with rotation for its build logs, CodeBuild project and artifact store/bucket (SSE-KMS). In the source and destination stacks SNS, SQS, CloudWatch Logs, Lambda environment variables, secrets and DynamoDB use AWS-managed keys, or a customer-managed key when you set `kms_key_arn`. |
| Exposure | Nothing is public: no function URLs, no API Gateway, Block Public Access on every bucket, `BucketOwnerEnforced` (ACLs disabled). |
| Change control | Pipelines never start from a push; a manual approval (on by default) shows what, where and which commit; executions are recorded. |
| Loop prevention | The export rule is scoped to the source instance and ignores rejected API calls, so imports never trigger exports. |

## Known security considerations

These are deliberate trade-offs of the sample. Each one has a matching production
recommendation in the next section.

| Item | Category | Rationale |
|---|---|---|
| Source and destination stacks use AWS-managed keys and SSE-S3 by default (CKV_AWS_145, CKV_AWS_158) | Security debt | Their keys would need policies for Connect, Lambda, SNS, SQS and cross-account readers, which depend on your deployment model. Both stacks accept `kms_key_arn`. |
| The created pipeline key grants `kms:*` to the account root | Security debt | Standard default key policy: key administration stays with the account and use is granted through IAM. The CloudWatch Logs statement is limited to the stack's build log groups. |
| No S3 server access logging (CKV_AWS_18) | Security debt | Needs a separate log bucket and policy per account. CloudTrail management events still record who changed the Connect configuration. |
| No Lambda code signing (CKV_AWS_272) | Security debt | Requires an AWS Signer profile and a CI build; the ZIPs are built locally by `package_lambdas.sh`. |
| Lambdas outside a VPC by default; `AWSLambdaVPCAccessExecutionRole` is attached when you set `vpc_subnet_ids` | Security debt | The functions call only AWS APIs (and optionally a Git server). Running in a VPC needs subnets, endpoints or NAT, which depend on your network. The managed policy is the AWS-documented policy for Lambda ENI management. |
| X-Ray statement uses `Resource: "*"` | Accepted (AWS limitation) | `xray:PutTraceSegments` and `xray:PutTelemetryRecords` do not support resource-level permissions (AWS Service Authorization Reference). |
| Broad `except Exception` in best-effort paths (notifications, Git publishing, housekeeping, per-item bulk loops) | Security debt | Each is annotated with the reason (`# noqa: BLE001 - ...`); errors are logged and classified so one failure does not abort a batch. Narrow them to specific exception types if you adapt the code. |
| Optional Bitbucket (third-party Git server) integration | Security debt | Off by default. Uses an HTTP access token from Secrets Manager, HTTPS only, TLS verification on, token never sent to redirect targets. |
| No secret rotation for the Git token (CKV2_AWS_57) | Security debt | Bitbucket tokens are issued by the Git server, not by AWS; rotate them there and update the secret. |
| No cross-region replication (CKV_AWS_144) | Security debt | Templates are also kept in Git; replication is a resilience choice. |
| Deletion protection on the mapping table is a variable (`deletion_protection`); buckets are not force-destroyed unless `force_destroy_buckets = true` | Security debt | Lets test accounts be torn down. Keep both at their defaults outside test accounts. |
| Promotion approval can be turned off per environment (`require_approval = false`) | Security debt | Convenient for test environments only. |
| The optional CloudTrail trail is single-Region, without CloudWatch Logs or SNS delivery (KICS 8173d5eb, 17b30f8f, 482b7d26; CKV2_AWS_10) | Security debt | It exists only to feed the exporter's EventBridge rule in the source Region when the account has no trail. Use your organisation trail in production. |

## Production hardening recommendations

| Recommendation | Checkov ID | Where |
|---|---|---|
| Set `kms_key_arn` to a customer-managed key with rotation enabled in the source and destination stacks; switch their S3 buckets to SSE-KMS and update the Lambdas' `ServerSideEncryption` parameter accordingly | CKV_AWS_145, CKV_AWS_158, CKV_AWS_147, CKV_AWS_219 | all stacks (`kms_key_arn` covers logs, SNS, SQS, secrets, Lambda environment and DynamoDB in source/destination, and logs, CodeBuild and the artifact store/bucket in pipeline) |
| Enable S3 server access logging (or CloudTrail data events) on the export, import and artifact buckets | CKV_AWS_18 | `source/storage.tf`, `destination/import_bucket.tf`, `pipeline/artifacts.tf` |
| Enable Lambda code signing and build the ZIPs in CI | CKV_AWS_272 | `modules/lambda_function` |
| Restrict the pipeline key's administration statement to your deployment role instead of the account root | - | `pipeline/kms.tf` |
| Set log retention to your audit requirement (default 365 days) | CKV_AWS_338 | `log_retention_days` |
| Replicate buckets to a second Region if you need regional resilience | CKV_AWS_144 | buckets |
| Add a CodeCommit approval-rule template if people commit to the repository directly | CKV2_AWS_37 | `source/repo.tf` |
| Rotate the Git access token at the Git server and update the secret | CKV2_AWS_57 | `source/secrets.tf` |
| Use your organisation's multi-Region trail instead of the optional one (`create_cloudtrail = false`), or send it to CloudWatch Logs / SNS if you need log search and alarms | CKV2_AWS_10 | `source/triggers.tf` |
| Run the Lambdas in private subnets with VPC endpoints (`vpc_subnet_ids`, `vpc_security_group_ids`) and replace `AWSLambdaVPCAccessExecutionRole` with an inline policy scoped to your subnets and security groups | - | source/destination stacks, `modules/lambda_function` |
| Narrow the broad `except Exception` handlers to the exceptions each path expects | - | `lambdas/*/src` |
| Attach a permissions boundary if your landing zone requires one (`permissions_boundary_arn`) | - | all stacks |
| Use a remote, encrypted, locked Terraform state per stack (`backend.tf.example`) | - | all stacks |
| Keep `deletion_protection = true` and `force_destroy_buckets = false` | - | destination, all stacks |
| Keep `STRICT_ARN_SUBSTITUTION=true` (exporter) and `FORCE_IMPORT_WITH_DUMMIES=false` (importer) | - | defaults |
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
repository with the same sensitivity as your Connect configuration.

## Resource cleanup

Destroy the stacks in reverse order (see [README.md](README.md#clean-up)):

1. `cd infra/pipeline && terraform destroy`
2. `cd infra/destination && terraform destroy` (once per target environment)
3. `cd infra/source && terraform destroy`

The pipeline stack's KMS key is scheduled for deletion after `kms_deletion_window_days` (default 30). Buckets that still hold objects are kept unless `force_destroy_buckets = true`, and the mapping
table is kept while `deletion_protection = true`: empty or delete them yourself, or set those
variables in test accounts first. Destroying a stack that **created** a Connect instance deletes
the instance; stacks pointed at an existing instance leave it untouched. Resources created by
the optional example script are listed in
[examples/complex-flow/README.md](examples/complex-flow/README.md#clean-up).
