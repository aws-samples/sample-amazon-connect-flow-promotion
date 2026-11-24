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
| S3 ObjectCreated | `Records[0].s3` | import the object (`_do_single_file_import`); if it references a flow/module/view not yet in the target, `_fallback_to_batch` imports the source environment multi-pass |
| EventBridge schedule | `action == "batch_import"` | newest export of every resource under a prefix |
| Manual / pipeline invocation | `flow_names` (or fallback) | newest export of each named resource (the promotion pipeline uses this, with `bucket` set to the environment's import bucket) |

```json
{"action": "batch_import", "source_env": "dev01", "flow_prefix": "...", "max_flows": 100}
{"source_env": "dev01", "flow_names": ["A", "B"], "change_id": "CHG0012345"}
```

Response: `{"statusCode": 200|207|4xx|500, "body": {"imported", "failed", "skipped", "results", ...}}`
(207 = partial success). The body also carries `passes`, `stopped_early`,
`order`, `cycles`, `leftover_stubs` and a `resolution` roll-up (dummies per
token, listing failures).

## How an import runs

1. **Load + normalise** every key once (wrapped Git shape or exporter S3 payload).
2. **Order** with `dependency_graph` (topological sort; cycles fall back to a stable order).
3. **Multi-pass loop** (`event_handlers._run_key_passes`, up to 5 passes):
   * pass 1 only: **stubs** for every missing resource (type-correct, marked);
   * every pass: resolve + `Create*`/`Update*Content` for each pending key;
   * a failure is retried next pass and only terminal on the final pass;
   * a pass that imports nothing stops the loop (`_record_no_progress`);
   * every line carries the pass number (`Imported (pass %d): %s`).
4. Archive imported objects (`_archive_after_success`, `ARCHIVE_AFTER_IMPORT`), report leftover stubs,
   SNS text summary (`_notify_batch_results`).

Stubs are created by `StubBuilderMixin` (`_autocreate_contact_flow_stub` /
`_autocreate_contact_flow_module_stub` / `_autocreate_view_stub`, duplicates via
`_handle_duplicate_flow`). Metadata repair is rule-driven in both directions
(`_repair_block_refs_from_metadata`). Module content gets designer positions,
dangling-transition and undeclared-output checks before upload
(`_ensure_action_positions`, `_collect_missing_transitions`,
`_collect_removable_setoutputs`). Unresolved flow references resolve to the
zero-UUID dummy `.../contact-flow/00000000-0000-0000-0000-000000000000`.

### Resolution (`MappingResolver` + 6 mixins)

Per placeholder: **live** lookup (exact, case-insensitive, env-swapped) ->
**override** from the mapping store -> **typed dummy** (`_dummy_lambda_arn`,
`_dummy_prompt_arn`, `_dummy_queue_arn`, `_dummy_contact_flow_arn`,
`_dummy_module_id`, `_dummy_view_arn`, ... via `_generate_dummy_arn`) with a
WARNING, a remediation hint and one summary line per import.

A document whose resolution produced dummies is **deferred** to the next pass
and fails on the final pass, unless `FORCE_IMPORT_WITH_DUMMIES=true`. Dummy
UUIDs are deterministic (uuid5) unless `STRICT_NO_RANDOM_SUBSTITUTION=false`.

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
| `MAPPING_STORAGE` | no | `connect_data_table` (`parameter_store` / `dynamodb` / `s3`); the destination stack sets `parameter_store` |
| `CONNECT_DATA_TABLE_NAME` | no | - |
| `MAPPING_TABLE_NAME` | no | `connect-flow-mappings` |
| `MAPPING_S3_BUCKET` | when `MAPPING_STORAGE=s3` | - (a bucket you own) |
| `MAPPING_S3_KEY` | no | `connect-flow-promotion/flow-mappings/{TARGET_ENV}.json` |
| `S3_BUCKET` | for batch and API imports | - (a bucket you own; S3-triggered imports use the event's bucket) |
| `ARCHIVE_AFTER_IMPORT` / `ARCHIVE_ROOT` | no | `true` / `archive` |
| `FORCE_IMPORT_WITH_DUMMIES` | no | `false` |
| `STRICT_NO_RANDOM_SUBSTITUTION` | no | `true` |
| `STRIP_DATA_TABLE_BLOCKS` | no | `false` |
| `STRIP_MODULE_INVALID_BLOCKS` | no | `false` |
| `DUMP_INVALID_MODULE_CONTENT` / `DUMP_INVALID_MODULE_TO_LOGS` | no | `false` |
| `BITBUCKET_PUSH_ENABLED` | no | `false` |
| `SNS_NOTIFICATION_TOPIC_ARN` | no | - (unset = SNS disabled) |
| `AWS_REGION` | no | set by Lambda |
| `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` | no | - |
| `LOG_LEVEL` / `LOG_FORMAT` | no | `INFO` / `json` |

No other environment variables are read.

## IAM

```
connect:CreateContactFlow, UpdateContactFlowContent, UpdateContactFlowMetadata,
        DescribeContactFlow, ListContactFlows,
        CreateContactFlowModule, UpdateContactFlowModuleContent, UpdateContactFlowModuleMetadata,
        DescribeContactFlowModule, ListContactFlowModules,
        CreateView, UpdateViewContent, DescribeView, ListViews,
        ListQueues, ListPrompts, ListHoursOfOperations, ListRoutingProfiles,
        ListQuickConnects, ListPhoneNumbersV2, ListLambdaFunctions,
        ListDataTables, ListDataTableValues
s3:GetObject, PutObject, DeleteObject  -> export bucket/prefix
ssm:GetParameter, GetParametersByPath  -> /connect-flow-promotion/*/flow-mappings/*
sns:Publish                            -> notification topic
```

Optional (without them those references become reported dummies): `connect:DescribeInstance` (account ID; STS fallback),
`ListBots`, `ListAgentStatuses`, `ListTaskTemplates`, `ListUsers`,
`ListSecurityProfiles`, `ListEvaluationForms`, `ListIntegrationAssociations`;
writes to the mapping store (`BatchCreateDataTableValue` /
`BatchUpdateDataTableValue`, `ssm:PutParameter`, `dynamodb:Query`/`PutItem`)
are used by `write_flow_mapping` only.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q         # unit tests, no AWS access needed
```

Package with [`infra/scripts/package_lambdas.sh`](../../infra/scripts/package_lambdas.sh).

## Exporter/importer contract

Token format and `_eq_`/`_plus_`/`_slash_` encoding; the wrapped JSON shape with
the specific `type`; module extras outside `Content`; the 10 ContactFlowTypes;
EventHook typing rules; folder names `contact-flows`, `contact-flow-modules`,
`views`. Changing any of these requires a matching change in the exporter.
