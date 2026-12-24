# Contact flow importer (AWS Lambda)

Part of the [Amazon Connect flow, module and view promotion](../../README.md) sample. Deployed by the
[destination stack](../../infra/destination), once per target environment. Runtime: Python 3.12.
Where the importer sits in the solution: [core export and import flow](../../docs/images/architecture-core-flow.svg)
and [architecture](../../docs/architecture.md). To deploy it with your own tooling instead, see
[Using your own infrastructure](../../README.md#using-your-own-infrastructure).

Imports templated Amazon Connect resources produced by the
[Contact Flow Exporter](../contact-flow-exporter) into a target instance,
resolving every `${<token>_<base64(key)>}` placeholder to target values,
ordering imports by dependency and creating/updating each resource.

## Triggers

| Trigger | Detected by | Behaviour |
|---|---|---|
| S3 ObjectCreated | `Records[0].s3` | import the object (`_do_single_file_import`), unless a newer save of the same resource exists; if it references a flow/module/view not yet in the target, `_fallback_to_batch` imports the source environment multi-pass. Records for another bucket than `S3_BUCKET` and objects under `PLAN_PREFIX` are ignored. No preflight, no rollback |
| EventBridge schedule | `action == "batch_import"` | newest export of every resource under a prefix. No preflight, no rollback |
| Manual / pipeline invocation | `flow_names` or `keys` | newest export of each named resource, or exactly the given keys (the promotion pipeline sends `keys`, `mode` and `rollback_on_failure`). Preflight and rollback |

```json
{"action": "batch_import", "source_env": "dev01", "flow_prefix": "...", "max_flows": 100}
{"source_env": "dev01", "flow_names": ["A", "B"], "change_id": "CHG0012345"}
{"source_env": "dev01", "bucket": "<S3_BUCKET>", "keys": ["connect-exports/contact-flows/dev01/<instance>/A_20250101T120000Z.json"],
 "change_id": "CHG0012345", "mode": "plan", "rollback_on_failure": true}
```

## Invocation contract

The request is a trust boundary: anyone allowed to invoke the function can send one. Violations
answer 400 before anything is read.

| Field | Rule |
|---|---|
| `source_env` | `^[A-Za-z0-9._-]{1,64}$`; default `SOURCE_ENV` |
| `bucket` | optional; must equal `S3_BUCKET` (`bucket not allowed` otherwise) |
| `flow_names` / `keys` | exactly one for an API import; at most 500. Keys must end with `.json`, contain no `..`, and start with `connect-exports/` or `<PLAN_PREFIX>/` |
| `flow_prefix` | same prefix rule as keys |
| `change_id` | at most 128 printable characters |
| `mode` | `apply` (default) or `plan` |
| `rollback_on_failure` | boolean, API imports; default `ROLLBACK_ON_FAILURE` |
| `max_flows`, `max_passes` | batch only; default 100 (at most 500) and 5 |

Response: `{"statusCode": 200|207|400|404|500, "body": {...}}`. 200 = nothing failed, was skipped or
rolled back and no release failed; 207 = otherwise; 404 = no requested name has an export.

| Body field | Mode | Meaning |
|---|---|---|
| `imported`, `unchanged`, `failed`, `skipped`, `rolled_back` | both | counts; `imported` = created + updated only |
| `results` | both | one row per resource: status `created`, `updated`, `unchanged`, `failed`, `skipped`, `rolled_back` or `planned` |
| `mode`, `change_id`, `trigger` | both | run identity |
| `plan` | plan | `{create, update, unchanged, unresolved}` |
| `order`, `cycles` | both | dependency order and cycles |
| `passes`, `max_passes`, `stopped_early`, `time_budget_exhausted`, `pending` | apply | multi-pass loop and time budget |
| `archived`, `archived_superseded`, `leftover_stubs` | apply | housekeeping |
| `preflight`, `rollback`, `rollback_results`, `release` | apply | safety steps |
| `listing_truncated`, `resolution` | apply | listing cap hit; dummy roll-up |

Field-by-field details: [promotion guide](../../docs/promotion-guide.md#response).

## How an import runs

1. **Load + normalise** every key once (wrapped Git shape or exporter S3 payload, schema 1 or 2;
   newer schema versions are rejected). Templates with `status: SAVED` are skipped unless
   `IMPORT_UNPUBLISHED=true`.
2. **Order** with `dependency_graph` (topological sort; cycles fall back to a stable order).
3. **Plan mode** stops here: `flow_importer.plan_documents` resolves against the live target with
   `List*` / `Describe*` calls only and returns one row per resource (`action`, `unresolved`,
   `changes`). No stub, no write, no archive, no SNS, no mapping write.
4. **Preflight** (API apply, `PREFLIGHT`): the same plan over the whole set. Any unresolved
   reference (unless `FORCE_IMPORT_WITH_DUMMIES=true`) or a planner error fails every resource and
   nothing is changed (`_preflight_passed`).
5. **Multi-pass loop** (`event_handlers._run_key_passes`, up to 5 passes):
   * pass 1 only: **stubs** for every missing resource (type-correct, marked);
   * every pass: resolve + `Create*`/`Update*Content` for each pending key;
   * before an update of a resource that existed before the run: compare with its current
     published content (equal = `unchanged`, no write); publish a version
     (`CREATE_VERSION_BEFORE_UPDATE`); with rollback on, journal its current state (unreadable =
     the resource fails instead of being overwritten);
   * a failure is retried next pass and only terminal on the final pass;
   * a pass that imports nothing stops the loop (`_record_no_progress`);
   * no new key starts when less than 30 s (journaled run: 30 s + 2 s x (journal size + 1)) is
     left; the rest is reported in `pending`;
   * every line carries the pass number (`Imported (pass %d): %s`).
6. **Rollback** (API apply with `rollback_on_failure`, `_rollback`): on any failure or time-out the
   journal is restored newest-first with the update APIs. Resources the run created are kept.
7. **Release** (`RELEASE_ALIAS_NAME`, `_publish_release`): only after a run with no failure, skip or
   rollback. A version and the alias for every flow and module; on the first failure the moved
   aliases go back.
8. **Archive** imported objects and every older version of them (`_archive_after_success`,
   `ARCHIVE_AFTER_IMPORT`; never in plan mode, after a rollback or under `PLAN_PREFIX`), report
   leftover stubs, emit EMF metrics (apply only), SNS text summary (`_notify_batch_results`; plans
   send nothing).

Stubs are created by `StubBuilderMixin` (`_autocreate_contact_flow_stub` /
`_autocreate_contact_flow_module_stub` / `_autocreate_view_stub`, duplicates via
`_handle_duplicate_flow`). Metadata repair is rule-driven in both directions
(`_repair_block_refs_from_metadata`). Module content gets designer positions,
dangling-transition and undeclared-output checks before upload
(`_ensure_action_positions`, `_collect_missing_transitions`,
`_collect_removable_setoutputs`). Unresolved flow references resolve to the
zero-UUID dummy `.../contact-flow/00000000-0000-0000-0000-000000000000`.

### Archive and listings

* Listings page through the whole prefix, up to `LIST_MAX_OBJECTS` (default 100,000) objects; at
  the cap the importer logs an ERROR and sets `listing_truncated: true`. Each listing keeps the
  newest export per resource; versions are matched with `connect_template.name_match_key`.
* `ARCHIVE_AFTER_IMPORT` (code default `false`; the stack sets it `true` only for its own import
  bucket) moves an imported key to `<ARCHIVE_ROOT>/imported/YYYY/MM/DD/<key>` and every OLDER version
  of the same resource to `<ARCHIVE_ROOT>/superseded/YYYY/MM/DD/<key>`. Newer versions are never
  touched. When an older version cannot be moved, the imported key stays too, so a later run never
  falls back to an older save.

### Resolution (`MappingResolver` + 6 mixins)

Per placeholder: **live** lookup (exact, case-insensitive, env-swapped) ->
**override** from the mapping store -> **typed dummy** (`_dummy_lambda_arn`,
`_dummy_prompt_arn`, `_dummy_queue_arn`, `_dummy_contact_flow_arn`,
`_dummy_module_id`, `_dummy_view_arn`, ... via `_generate_dummy_arn`) with a
WARNING, a remediation hint and one summary line per import.

A document whose resolution produced dummies is **deferred** to the next pass
and fails on the final pass, unless `FORCE_IMPORT_WITH_DUMMIES=true`. Dummy
UUIDs are deterministic (uuid5) unless `STRICT_NO_RANDOM_SUBSTITUTION=false`.

Override ARNs are confined to the target: partition and Region of the target, account = the target
account or one in `ALLOWED_OVERRIDE_ACCOUNTS`, and for instance-scoped Connect ARNs the target
instance. Anything else is ignored with a WARNING. The importer's own `source flow ID -> target flow
ARN` records (`write_flow_mapping`) use the token `contact_flow_id`, apart from operators'
`contact_flow` overrides; they and UUID-keyed `contact_flow` entries are used only while the target
flow still exists.

| Token | Output |
|---|---|
| `contact_flow` | flow ARN (of the type the block/hook requires) |
| `contact_flow_module` | bare UUID; `<uuid>:$LATEST` in `InvokeFlowModule` |
| `view` | view ARN; `:$LATEST` for `ShowView` / view EventHooks (never doubled) |
| `data_table` | target `DataTableId` (ARN only for `...Arn` parameters) |
| everything else | full ARN |

Also repaired: raw source ARNs (`_resolve_raw_source_arns`, `_repair_block_arns`,
plus source-account Lambda / SNS / SQS / Kinesis / Firehose / Lex ARNs), bare
source UUIDs in typed parameters, names recovered from metadata
(`_find_module_name_for_uuid`, `_find_module_name_in_metadata`,
`_find_prompt_name_in_metadata`, `_resolve_module_alias`), static and dynamic
Data Tables (`_normalize_dynamic_data_table_ids` and friends), ActionMetadata
refs and `displayName`s, and env tokens in display names
(`_swap_env_in_metadata_display_names`, `_deep_swap_env_token`).

## Metrics

One EMF record per apply invocation (namespace `METRICS_NAMESPACE`, default
`ConnectFlowPromotion`; dimension `Function`): `ResourcesImported`, `ResourcesUnchanged`,
`ResourcesFailed`, `ResourcesRolledBack`, `LeftoverStubs`, `UnresolvedReferences`. The destination
stack alarms on `ResourcesFailed`, `ResourcesRolledBack` and `LeftoverStubs`. Plans emit nothing.

## Proxy

`_setup_proxy_environment()` runs before any boto3 import, fills
`HTTPS_PROXY`/`HTTP_PROXY` only when unset, and **extends** `NO_PROXY`: if the
S3 endpoints are already present the value is left as-is (VPC endpoints in
use); otherwise the required endpoints are appended and caller entries are
preserved. (The exporter overwrites - different deployment contract.)

## Environment

| Variable | Req | Default |
|---|---|---|
| `TARGET_INSTANCE_ID` | yes | - |
| `TARGET_ENV` | yes | - |
| `SOURCE_ENV` | no | `dev01` |
| `S3_BUCKET` | for batch and API imports | - (a bucket you own; a request `bucket` must equal it; S3 events for other buckets are ignored) |
| `PLAN_PREFIX` | no | `plans` (prefix of plan deliveries; readable by requests, never archived or S3-imported) |
| `LIST_MAX_OBJECTS` | no | `100000` (objects one listing may scan) |
| `MAPPING_STORAGE` | no | `connect_data_table` (`parameter_store` / `dynamodb` / `s3`); the destination stack sets `parameter_store` |
| `CONNECT_DATA_TABLE_NAME` | no | - |
| `MAPPING_TABLE_NAME` | no | `connect-flow-mappings`; the destination stack sets `<prefix>-<target_env>-flow-mappings` |
| `MAPPING_S3_BUCKET` | when `MAPPING_STORAGE=s3` | - (a bucket you own) |
| `MAPPING_S3_KEY` | no | `connect-flow-promotion/flow-mappings/{TARGET_ENV}.json` |
| `ARCHIVE_AFTER_IMPORT` / `ARCHIVE_ROOT` | no | `false` / `archive` |
| `IMPORT_UNPUBLISHED` | no | `false` (environment only; no request field can override it) |
| `PREFLIGHT` | no | `true` |
| `ROLLBACK_ON_FAILURE` | no | `true` (default of the request's `rollback_on_failure`) |
| `CREATE_VERSION_BEFORE_UPDATE` | no | `true` |
| `RELEASE_ALIAS_NAME` | no | empty = off |
| `ALLOWED_OVERRIDE_ACCOUNTS` | no | empty (comma-separated 12-digit account IDs; invalid entries are ignored) |
| `METRICS_NAMESPACE` | no | `ConnectFlowPromotion` |
| `FORCE_IMPORT_WITH_DUMMIES` | no | `false` |
| `STRICT_NO_RANDOM_SUBSTITUTION` | no | `true` |
| `STRIP_DATA_TABLE_BLOCKS` | no | `false` |
| `STRIP_MODULE_INVALID_BLOCKS` | no | `false` |
| `DUMP_INVALID_MODULE_CONTENT` / `DUMP_INVALID_MODULE_TO_LOGS` | no | `false` |
| `BITBUCKET_PUSH_ENABLED` | no | `false` |
| `SNS_NOTIFICATION_TOPIC_ARN` | no | - (unset = SNS disabled) |
| `AWS_REGION` | no | set by Lambda (`us-east-1` outside Lambda) |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | no | - |
| `LOG_LEVEL` / `LOG_FORMAT` | no | `INFO` / `json` |

No other environment variables are read.

## IAM

What the destination stack grants (all Connect actions on the one target instance and its
phone numbers):

```
connect:CreateContactFlow, UpdateContactFlowContent, UpdateContactFlowMetadata,
        DescribeContactFlow, ListContactFlows,
        CreateContactFlowModule, UpdateContactFlowModuleContent, UpdateContactFlowModuleMetadata,
        DescribeContactFlowModule, ListContactFlowModules,
        CreateView, UpdateViewContent, DescribeView, ListViews,
        ListQueues, ListPrompts, ListHoursOfOperations, ListRoutingProfiles,
        ListQuickConnects, ListPhoneNumbersV2, ListLambdaFunctions,
        ListDataTables, ListDataTableValues,
        DescribeInstance, ListBots, ListAgentStatuses, ListTaskTemplates, ListUsers,
        ListSecurityProfiles, ListEvaluationForms, ListIntegrationAssociations
s3:ListBucket                         -> the bucket it reads
s3:GetObject, GetObjectTagging        -> <export_prefix>/* and plans/*
sns:Publish                           -> import notification topic
```

Only with the matching setting:

| Setting | Actions |
|---|---|
| `archive_after_import` | `s3:PutObject`, `s3:PutObjectTagging` on `<archive_root>/*`; `s3:DeleteObject` on `<export_prefix>/*` |
| `create_version_before_update` or `release_alias_name` | `connect:CreateContactFlowVersion`, `CreateContactFlowModuleVersion` (`CreateViewVersion` with `create_version_before_update` only) |
| `release_alias_name` | `connect:ListContactFlowAliases`, `DescribeContactFlowAlias`, `CreateContactFlowAlias`, `UpdateContactFlowAlias` and the four `...ContactFlowModuleAlias` equivalents. The four flow-alias action names are not yet listed in the Service Authorization Reference; they match the API names |
| `mapping_storage = parameter_store` | `ssm:GetParameter`, `GetParametersByPath`, `PutParameter` on `/connect-flow-promotion/<target_env>/flow-mappings/*` |
| `mapping_storage = dynamodb` | `dynamodb:Query`, `PutItem` on the mapping table |
| `mapping_storage = s3` | `s3:GetObject`, `PutObject` on `connect-flow-promotion/flow-mappings/<target_env>.json` |
| `mapping_storage = connect_data_table` | `connect:BatchCreateDataTableValue`, `BatchUpdateDataTableValue` |
| `dump_invalid_module_content` | `s3:PutObject` on `<archive_root>/invalid-modules/<target_env>/*` |

The importer has no Connect delete action. The optional `List*` actions and `DescribeInstance`
(account ID; STS fallback) can be dropped: those references then become reported dummies. Mapping
writes are used by `write_flow_mapping` only. The `lambda_function` module adds logs, the DLQ, X-Ray
and, with `kms_key_arn`, `kms:Decrypt` / `kms:GenerateDataKey`.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q         # unit tests, no AWS access needed
```

Package with [`infra/scripts/package_lambdas.sh`](../../infra/scripts/package_lambdas.sh).

## Exporter/importer contract

The shared rules live in [`lambdas/shared/connect_template.py`](../shared/connect_template.py),
copied into both ZIPs and embedded next to `promote.py`: the token format and the
`_eq_`/`_plus_`/`_slash_` encoding, template schema versions (1 and 2: `schema_version`, `status`,
`references`), the S3 and Git naming of a resource (`git_file_name`, `s3_key_stem`,
`name_match_key`) and the SHA-256 of a template. Also part of the contract: the wrapped JSON shape
with the specific `type`; module extras outside `Content`; the 10 ContactFlowTypes; EventHook typing
rules; folder names `contact-flows`, `contact-flow-modules`, `views`. Changing any of these requires
a matching change in the exporter. `lambdas/shared/tests` covers the shared module
(`cd ../shared && python -m pytest -q`).
