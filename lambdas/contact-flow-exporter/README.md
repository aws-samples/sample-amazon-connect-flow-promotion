# Contact flow exporter (AWS Lambda)

Part of the [Amazon Connect flow, module and view promotion](../../README.md) sample.

Exports Amazon Connect contact flows, flow modules and views to Amazon S3 and Git (AWS CodeCommit
and/or Bitbucket) as **environment-portable templates**. Every environment-specific ARN/UUID is
replaced with a `${<token>_<base64(key)>}` placeholder that the
[Contact Flow Importer](../contact-flow-importer) resolves against a target
instance.

Deployed by the [source stack](../../infra/source). Runtime: Python 3.12. Where the exporter sits
in the solution: [core export and import flow](../../docs/images/architecture-core-flow.svg) and
[architecture](../../docs/architecture.md). To deploy it with your own tooling instead, see
[Using your own infrastructure](../../README.md#using-your-own-infrastructure).

## Trigger

EventBridge rule on CloudTrail (created by the source stack, scoped to the source instance and
ignoring rejected calls):

```json
{
  "source": ["aws.connect"],
  "detail-type": ["AWS API Call via CloudTrail"],
  "detail": { "eventName": [
    "UpdateContactFlowContent", "CreateContactFlow", "PublishFlowVersion",
    "UpdateContactFlowModuleContent", "CreateContactFlowModule",
    "UpdateViewContent", "CreateView"
  ]}
}
```

Bulk export: publish a resource named `rd-flow-bulk*` / `rd-module-bulk*` /
`rd-view-bulk*` (case-insensitive prefix; three separate detectors in
`event_router`). There is no manual/direct invocation path: the instance ID
always comes from the CloudTrail event, never from the environment.
Trigger resources are never exported (`_is_export_excluded`).

## Layout (`src/`)

| File | Responsibility |
|---|---|
| `lambda_handler.py` | Entry point; `_setup_proxy_environment()` **before** boto3 import; env validation; routing |
| `connect_api_client.py` | `_get_boto3_clients` + the six `_describe_*_with_retry` / `_list_*_paginated_with_retry` wrappers |
| `resource_types.py` | `ARN_REGISTRY` (29 entries, data only) - the only file edited to add a resource type |
| `arn_substitution.py` | Registry-driven substitution engine (ARNs, module IDs, event hooks, Data Tables, ActionMetadata) |
| `resource_resolvers.py` | Lazy, cached UUID -> Name tables per instance |
| `data_table_resolver.py` | Resolver factory (fixed 300 s TTL) + Data Table map |
| `event_router.py` | `determine_resource_type`, `normalize_resource_id`, `extract_resource_ids(detail, resource_type)`, the `_is_*_bulk_trigger` detectors, `_maybe_dispatch_bulk_export`, `_maybe_mirror_deletions` |
| `flow_exporter.py` | Single resource: fetch -> substitute -> S3 -> Git |
| `bulk_exporter.py` | `_collect_unique_flows`, `_export_single_flow`, `_bulk_export_all_flows/modules/views` |
| `codecommit_publisher.py` | AWS CodeCommit publisher (never raises), same public functions and repository layout as `bitbucket_publisher` (it imports the layout from it): `push_to_codecommit`, `push_manifest_to_codecommit`, `delete_stale_from_codecommit`. Uses the CodeCommit API with the Lambda's IAM role - no secrets, no clone; no empty commits; retries when the branch moves |
| `bitbucket_publisher.py` | dulwich Git-over-HTTPS publisher (never raises): `_get_or_clone_repo`, `_write_commit_push_with_reclone`, `_handle_divergence_and_retry_push`, credentials via `_ensure_credentials` / `_resolve_credentials` / `_load_credentials_from_secret`, URLs via `_auth_url` / `_safe_url` |
| `retry_utils.py` | `retry_with_backoff`, `retry_operation`, `is_retryable_error` |
| `smoke_test_registry.py` | Straight-line script (0 defs) exercising every registry entry, no AWS creds |

Public API: the functions named above plus `flow_exporter.export_resource`. Every other top-level function is `_private`, and the
`event_router` / `bulk_exporter` / `flow_exporter` private names are part of
the cross-module contract.

## Proxy

`_setup_proxy_environment()` fills `HTTPS_PROXY`/`HTTP_PROXY` only when unset
and **overwrites** `NO_PROXY`/`no_proxy` with the hardcoded endpoint list
(metadata endpoints, localhost, the placeholder corporate domains
`.corp.example.com` and `.srv.corp.example.com` - **edit them in
`lambda_handler.py` for your network** - and
the S3 / SSM / DynamoDB / Secrets Manager regional endpoints). An inherited
`NO_PROXY` is deliberately discarded - a stale value from a previous deployment
routed Secrets Manager through the proxy and the secret policy (which requires
`aws:sourceVpce`) denied the call. The importer *extends* instead.

## Output

* **S3:** `{S3_PREFIX}/{folder}/{INFRA_ENV}/{instance_id}/{Name}_{YYYYMMDDTHHMMSSZ}.json`
* **Git:** `{folder}/{Name}.json` in the wrapped format (`resource_name`,
  `resource_type`, specific `type`, `description`, `content`; modules also
  `module_settings` / `external_invocation_configuration`), plus `manifest.json`
  after each bulk export.

## Environment

| Variable | Req | Default |
|---|---|---|
| `S3_BUCKET` | yes | - |
| `INFRA_ENV` | yes | - |
| `S3_PREFIX` | no | `connect-exports` |
| `AWS_REGION` | no | set by Lambda |
| `ENABLE_ARN_SUBSTITUTION` | no | `true` |
| `STRICT_ARN_SUBSTITUTION` | no | `true` |
| `MIRROR_DELETIONS` | no | `true` |
| `BULK_EXPORT_TRIGGER_NAME` / `MODULE_BULK_EXPORT_TRIGGER_NAME` / `VIEW_BULK_EXPORT_TRIGGER_NAME` | no | `rd-flow-bulk` / `rd-module-bulk` / `rd-view-bulk` |
| `HTTPS_PROXY`, `HTTP_PROXY`, `LOG_LEVEL` | no | - |
| `CODECOMMIT_REPOSITORY` | no | repository name; unset = CodeCommit publisher off. Independent of Bitbucket - both can be on |
| `CODECOMMIT_BRANCH` | no | branch to commit to (default `main`) |
| `CODECOMMIT_PUSH_ENABLED` | no | master switch (default `true`; only effective when a repository is set) |
| `CODECOMMIT_GIT_AUTHOR` | no | `Name <email>` for commits (default: the Bitbucket author) |
| `BITBUCKET_*` | no | see the header of `bitbucket_publisher.py` (clone URL is always `{BITBUCKET_BASE_URL}/scm/{BITBUCKET_PROJECT}/{BITBUCKET_REPO}.git`) |

## IAM

```
connect:DescribeContactFlow, ListContactFlows, DescribeContactFlowModule,
        ListContactFlowModules, DescribeView, ListViews, ListQueues,
        ListRoutingProfiles, ListPrompts, ListHoursOfOperations, ListQuickConnects,
        ListUsers, ListSecurityProfiles, ListAgentStatuses, ListPhoneNumbersV2,
        ListTaskTemplates, ListLambdaFunctions, ListDataTables,
        ListEvaluationForms, ListIntegrationAssociations
s3:PutObject                   -> arn:aws:s3:::<bucket>/<prefix>/*
secretsmanager:GetSecretValue  -> the Bitbucket auth secret
codecommit:GetBranch, GetFile, GetFolder, PutFile, CreateCommit, GetRepository -> the one CodeCommit repository (only when CODECOMMIT_REPOSITORY is set)
```

Each `List*` permission lets the exporter name one reference type; without it that type is
unresolvable and strict mode fails the export (loudly, by design).

## Optional private CA

For a Git server behind a private certificate authority, add the CA chain as
`src/certs/custom-ca-bundle.pem` before packaging; `bitbucket_publisher` prefers it and otherwise
uses the system trust store. The file is git-ignored.

## Packaging note

boto3/botocore are pinned and **must be bundled**: the `CAMPAIGN` flow type,
module `Settings`/`ExternalInvocationConfiguration` and the Data Table APIs
need a newer botocore than the Lambda runtime ships.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q                       # unit tests, no AWS access needed
cd src && python smoke_test_registry.py   # every ARN_REGISTRY entry round-trips
```

Package with [`infra/scripts/package_lambdas.sh`](../../infra/scripts/package_lambdas.sh).
