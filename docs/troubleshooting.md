# Troubleshooting

To place a symptom on the path from source to target, see the
[core export and import flow](images/architecture-core-flow.svg) and
[architecture](architecture.md).

Logs: exporter `/aws/lambda/<prefix>-<source_env>-flow-exporter`, importer
`/aws/lambda/<prefix>-<target_env>-flow-importer`, promotion builds
`/aws/codebuild/<prefix>-promote-<env>`. Failed asynchronous invocations land in each function's
dead-letter queue (`<function>-dlq`).

## Export

| Symptom | Cause | Fix |
|---|---|---|
| Saving a flow exports nothing | The account has no CloudTrail trail, so EventBridge never receives `AWS API Call via CloudTrail` events | Set `create_cloudtrail = true` in the source stack, or confirm an existing trail logs management events in the Region |
| Nothing exported, and the change was in another instance | The rule matches the **source instance only** (this is what prevents import -> export loops) | Expected |
| `Could not extract instance/resource ID` | Old exporter version receiving events for API calls Connect rejected | Current versions ignore events with an `errorCode`; redeploy the source stack |
| `UnresolvedResourceError` (strict mode) | A reference could not be turned into a name: a `List*` permission is missing or the referenced resource was deleted | Check the log for the resource type, fix the permission or the flow. Do not turn strict mode off for production templates: a template that silently references the source environment is worse than none |
| Bulk export exported fewer resources than expected | Bulk trigger resources themselves are never exported; failed exports are listed in the response | Check `failed` / `skip_reasons` in the log line `Response 200: {..."bulk": true...}` |
| `CodeCommit push failed (codecommit_config)` | Repository missing or `CODECOMMIT_REPOSITORY` wrong | Check `repo_name` / `repo_create` in the source stack. S3 export still succeeded |
| `Bitbucket push ... account locked` | The Git server put the service account behind a CAPTCHA | A person must log in and clear it; the exporter deliberately does not retry |

## Import

| Symptom | Cause | Fix |
|---|---|---|
| `unresolved reference(s): ['lambda:<name>']` | No function with that name (environment token swapped) is **associated** with the target instance | Deploy the function in the target account and associate it with the instance, or add a mapping override |
| `unresolved reference(s): ['queue:<name>']` (or prompt, hours, user, ...) | Environment resource missing in the target | Create it with the same name, or add an override in the mapping store |
| Flow imported but shows broken names in the console designer | Metadata references outdated | Re-import; the importer repairs `ActionMetadata`. Report a reproducible case |
| `InvalidContactFlowException` with `problems` | Connect rejected the resolved content | The log shows Connect's `problems` list. For modules, `STRIP_MODULE_INVALID_BLOCKS` and `DUMP_INVALID_MODULE_CONTENT` help diagnose |
| `stopped_early: true` | A pass made no progress (every remaining resource keeps failing) | The listed failures are the root cause; the templates stay in the bucket for the next run |
| A resource deleted in the source still exists in the target | By design: imports never delete | Retire it in the target deliberately |
| S3-event trigger rejected at plan time | The bucket is in another account or Region | Use the pipeline, `import_schedule_expression` or a manual invocation |

## Pipeline

| Symptom | Cause | Fix |
|---|---|---|
| `RESOURCES is empty` | A promotion was started without a selection | Pass `RESOURCES` (names or `ALL`) |
| `not found in the repository: [...]` | Names are matched exactly as shown in Connect | Check spelling and case; look in `contact-flows/`, `contact-flow-modules/`, `views/` |
| `AccessDenied` on `sts:AssumeRole` | The tooling account is not in the destination's `pipeline_account_ids`, or `name_prefix` differs between the stacks | Fix the destination stack, or set `name_prefix` in the environment entry |
| Approval shows the wrong commit / variables | Executions are queued (`QUEUED` mode); an older one may be waiting | Reject the stale execution |
| Build fails after delivery: `the import did not fully succeed` | The importer reported failures (see the build log for each resource) | Fix the cause and re-run; delivered templates stay in the import bucket |

## Deployment

| Symptom | Cause | Fix |
|---|---|---|
| `ServiceQuotaExceededException` creating a Connect instance | Per-account, per-Region instance quota reached | Use an existing instance (`create_connect_instance = false` + its ID) or request a quota increase |
| `terraform test` fails with unknown `mock_provider` | Terraform older than 1.7 | Upgrade Terraform |
| Plan shows an update to a Lambda although nothing changed | The ZIP was re-packaged (archive metadata changes the hash) | Harmless; the deployed code is identical |
