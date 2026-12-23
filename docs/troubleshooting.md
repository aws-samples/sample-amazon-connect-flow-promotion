# Troubleshooting

To place a symptom on the path from source to target, see the
[core export and import flow](images/architecture-core-flow.svg) and
[architecture](architecture.md).

Logs: exporter `/aws/lambda/<prefix>-<source_env>-flow-exporter`, importer
`/aws/lambda/<prefix>-<target_env>-flow-importer`, promotion builds (Plan and Promote)
`/aws/codebuild/<prefix>-promote-<env>`. Failed asynchronous invocations land in each function's
dead-letter queue (`<function>-dlq`). Alarms notify `<prefix>-<env>-alarms`
([alarm list](../infra/README.md#alarms)).

## Export

| Symptom | Cause | Fix |
|---|---|---|
| Saving a flow exports nothing | The account has no CloudTrail trail, so EventBridge never receives `AWS API Call via CloudTrail` events | Set `create_cloudtrail = true` in the source stack, or confirm an existing trail logs management events in the Region |
| Nothing exported, and the change was in another instance | The rule matches the **source instance only** (this is what prevents import -> export loops) | Expected |
| `Could not extract instance/resource ID` | Old exporter version receiving events for API calls Connect rejected | Current versions ignore events with an `errorCode`; redeploy the source stack |
| `UnresolvedResourceError` (strict mode) | A reference could not be turned into a name: a `List*` permission is missing or the referenced resource was deleted | Check the log for the resource type, fix the permission or the flow. Do not turn strict mode off for production templates: a template that silently references the source environment is worse than none |
| An edit saved in the console is not in the export | The resource is published, and the exporter exports the **published** content; a draft saved on top is not exported | Publish the change |
| Template has `status: SAVED` | The resource was never published, so its saved content was exported | Publish it in the source, or allow it explicitly (`allow_unpublished` in the pipeline and `import_unpublished` in the destination) |
| `GitPublishError` in the log; `GitPublishFailures` alarm; messages in the exporter DLQ | `git_publish_required = true` (default): CodeCommit or Bitbucket failed after the S3 write. Lambda retried the event twice, then sent it to the DLQ | Fix the repository or credentials, then publish the resource again or run a bulk export. The S3 template was written |
| Bulk export exported fewer resources than expected | Bulk trigger resources themselves are never exported; failed exports are listed in the response | Check `failed` / `skip_reasons` in the log line `Response 200: {..."bulk": true...}` (207 when something failed or the run is incomplete) |
| Response `incomplete: true` | The bulk export reached the Lambda deadline and continues in a new asynchronous invocation (`continuation`) | Expected; follow `round` in the next log entries |
| `BulkExportIncomplete` alarm | An incomplete bulk export could not schedule its continuation: `bulk_export_continuation = false`, no progress in a round, 50 rounds reached, or the self-invoke failed | Read the log line before the response (`not continuing`, `Could not send the bulk export continuation`). Check `lambda:InvokeFunction` on the exporter itself, then publish the bulk trigger again |
| Reconciliation run logs `Response 400` with `instance_id is required (or set CONNECT_INSTANCE_ID on the exporter)` | The schedule sends `bulk_export` without `instance_id`, and the source stack does not set the exporter's `CONNECT_INSTANCE_ID` | Add `CONNECT_INSTANCE_ID = local.source_instance_id` to the exporter environment in `infra/source/lambda.tf` and apply. Until then, use the `rd-*-bulk` triggers |
| `instance_id does not match CONNECT_INSTANCE_ID` | A `bulk_export` request named another instance | Send the source instance ID, or none |
| `CodeCommit push failed (codecommit_config)` | Repository missing or `CODECOMMIT_REPOSITORY` wrong | Check `repo_name` / `repo_create` in the source stack. S3 export still succeeded |
| `Bitbucket push ... account locked` | The Git server put the service account behind a CAPTCHA | A person must log in and clear it; the exporter deliberately does not retry or raise |

## Import

| Symptom | Cause | Fix |
|---|---|---|
| `unresolved reference(s): ['lambda:<name>']` | No function with that name (environment token swapped) is **associated** with the target instance | Deploy the function in the target account and associate it with the instance, or add a mapping override |
| `unresolved reference(s): ['queue:<name>']` (or prompt, hours, user, ...) | Environment resource missing in the target | Create it with the same name, or add an override in the mapping store |
| Every resource fails with `preflight: unresolved reference(s) ...; nothing was changed` | The preflight of an API import found a reference it cannot resolve. A resource without its own gap lists every gap of the set, because those stop it too | Fix the listed references (create the resource, add an override, or include the referenced module/view/flow) and run again |
| `preflight: could not run (...)` | The planner failed (for example a Connect throttling or permission error), so the import stopped before any write | Fix the error in the message and run again |
| Rows `rolled_back`, `rollback: true` | A resource failed (or time ran out) in an API import with `rollback_on_failure`; the overwritten resources were restored | Fix the failed resource (its row has the error). Resources the run created are kept, with a note |
| `rollback_results` row `restore_failed` | A restore call failed | Restore that resource by hand; the log names the version (`previous_version`) that holds its previous content |
| `current state could not be read for rollback ...; not overwritten` | With rollback on, the importer could not Describe a resource it was about to overwrite | Check the importer's Describe permissions and Connect throttling, then run again |
| `release` rows `release_failed` / `release_reverted`, HTTP 207 | Creating a version or moving the alias failed; the aliases this run moved are back on their previous versions | Check the importer role's version and alias permissions and Connect's version quota. The content import itself succeeded |
| Row `skipped`, reason `unpublished in source (status SAVED)` | The template was exported from a never-published resource and `IMPORT_UNPUBLISHED` is not `true` | Publish it in the source and export again, or set `import_unpublished = true` |
| Row `skipped`, reason `superseded by newer export ...` | An S3 event arrived for an older save of a resource that has a newer export | Expected: the newer export is the one to import |
| `unchanged` count instead of `imported` | The resolved content already equals the target's published content; nothing was written | Expected |
| `listing_truncated: true`, ERROR `stopped after ... objects (LIST_MAX_OBJECTS)` | A prefix holds more objects than `LIST_MAX_OBJECTS` (default 100,000); resources or newer versions past the cap were not seen | Archive old objects (`archive_superseded_exports`, `archive_after_import`), import by `keys`, or raise the importer's `LIST_MAX_OBJECTS` environment variable (the destination stack does not set it) |
| `400 bucket not allowed` | The request's `bucket` differs from the importer's `S3_BUCKET` | Send the configured bucket, or omit `bucket` |
| `400 key not allowed` / `flow_prefix must start with ...` | A key or prefix is outside `connect-exports/` and `plans/`, contains `..`, or (keys) does not end with `.json` | Use the exporter's keys |
| `override for <token> ... ignored: ...` warning | The override ARN's partition, Region, account or Connect instance is not the target's | Fix the override, or add the account to `allowed_override_accounts` |
| Flow imported but shows broken names in the console designer | Metadata references outdated | Re-import; the importer repairs `ActionMetadata`. Report a reproducible case |
| `InvalidContactFlowException` with `problems` | Connect rejected the resolved content | The log shows Connect's `problems` list. For modules, `STRIP_MODULE_INVALID_BLOCKS` and `DUMP_INVALID_MODULE_CONTENT` help diagnose |
| `stopped_early: true` | A pass made no progress (every remaining resource keeps failing), or the time budget ran out (`time_budget_exhausted`) | The listed failures are the root cause; the templates stay in the bucket for the next run. Re-invoke with the `pending` keys |
| A resource deleted in the source still exists in the target | By design: imports never delete | Retire it in the target deliberately |
| S3-event trigger rejected at plan time | The bucket is in another account or Region | Use the pipeline, `import_schedule_expression` or a manual invocation |

## Pipeline

| Symptom | Cause | Fix |
|---|---|---|
| `RESOURCES is empty and RELEASE is none` | A promotion was started without a selection | Pass `RESOURCES` (names or `ALL`) or `RELEASE` |
| `RESOURCES and RELEASE are both set` | Both variables have a value | Set the other one to `none` |
| `release manifest releases/<name>.json is not in this commit` | The manifest is missing at the commit the execution read | Commit it, or pin the execution to a commit that has it |
| `<name> must be true or false` | A boolean variable (`DRY_RUN`, `INCLUDE_DEPENDENCIES`, `ATOMIC`) has another value | Use `true` or `false` |
| `not found in the repository: [...]` | Names are matched exactly as shown in Connect | Check spelling and case (the error suggests close matches); look in `contact-flows/`, `contact-flow-modules/`, `views/` |
| `unpublished template(s) (status SAVED) selected` | A selected template was never published in the source | Publish it in the source, or set `allow_unpublished` for this environment (and `import_unpublished` in its destination) |
| `the plan is not clean, so nothing will be promoted` | The Plan stage found unresolved references or failed rows | Fix the listed references; nothing was changed in the target |
| `order gate: promote to <env> first, then promote the same commit here` | `promote_after` is set and a template was never promoted to `<env>`, or differs from what `<env>` got | Promote to `<env>` first, then start this pipeline with `--source-revisions ... revisionValue=<the commit <env> got>` |
| `... started this execution and approved it; require_distinct_approver needs someone else` | The starter approved their own execution | Start a new execution and let another person approve it |
| `cannot verify the approval of execution ...` | With `require_distinct_approver`, the approver or the starter could not be read | Promote through the pipeline (not a manual build); check the build role's `codepipeline:GetPipelineExecution` and `ListActionExecutions` |
| `importer busy (TooManyRequestsException); retrying` | Another import is running (reserved concurrency 1) | Expected; the build waits up to about 10 minutes. After that, `the importer stayed busy`: re-run the action |
| `AccessDenied` on `sts:AssumeRole` | The tooling account is not in the destination's `pipeline_account_ids`, or the build role's name differs from the destination's `pipeline_role_name` (default `<prefix>-<env>-promote-codebuild`), or the caller lacks `sts:SetSourceIdentity` | Compare `promotion_trusted_role_arns` (destination) with `codebuild_role_arns` (pipeline); set `pipeline_role_name` or `name_prefix` in the environment entry |
| An approver cannot approve | The person lacks `codepipeline:PutApprovalResult` on that pipeline's Approve action | Attach the policy from `approver_policy_arns` |
| Approval shows the wrong commit / variables | Executions are queued (`QUEUED` mode); an older one may be waiting | Reject the stale execution |
| Build fails after delivery: `the import did not fully succeed` | The importer reported failed, skipped or rolled-back resources, pending resources, a release alias that did not move, or a status other than 200 | Fix the cause listed per resource and re-run; delivered templates stay in the import bucket. With `ATOMIC=true` the overwritten resources were restored |
| `the templates were promoted, but recording them in <table> failed` | The import succeeded; the promotions table write failed | Re-run the Promote action: unchanged templates are not modified again and the record is written |

## Alarms and notifications

| Symptom | Cause | Fix |
|---|---|---|
| No alarm or import emails arrive | The subscription is still pending: each address in `alarm_emails` / `notification_emails` must confirm the email from Amazon SNS | Confirm it (check spam folders); `aws sns list-subscriptions-by-topic` shows `PendingConfirmation` |
| Alarm state changes to `ALARM`, but no email is sent | The topic's KMS key does not let CloudWatch use it. With your own `kms_key_arn`, its policy must allow `cloudwatch.amazonaws.com` `kms:Decrypt` and `kms:GenerateDataKey*`; a topic in `alarm_topic_arn` must also allow `sns:Publish` from `cloudwatch.amazonaws.com` | Fix the key or topic policy, then test with `aws cloudwatch set-alarm-state --alarm-name <prefix>-<env>-flow-exporter-errors --state-value ALARM --state-reason test` |
| `alarm_emails subscribe to the topic this stack creates` at plan time | `alarm_emails` and `alarm_topic_arn` are both set | Subscribe to your own topic where it is managed |
| `<function>-dlq-messages` alarm | An event was never processed; it stays 14 days in the DLQ | Read the message, fix the cause, then replay or discard it |
| Topic replaced after an upgrade, subscriptions pending again | The import notification topic name now includes `target_env` | Confirm again, or keep the old name with `import_notification_topic_name` ([Migration](../infra/README.md#migration)) |

## Deployment

| Symptom | Cause | Fix |
|---|---|---|
| `ServiceQuotaExceededException` creating a Connect instance | Per-account, per-Region instance quota reached | Use an existing instance (`create_connect_instance = false` + its ID) or request a quota increase |
| `terraform test` fails with unknown `mock_provider` | Terraform older than 1.7 | Upgrade Terraform |
| Plan shows an update to a Lambda although nothing changed | The ZIP was re-packaged (archive metadata changes the hash) | Harmless; the deployed code is identical |
| Plan warning `destination_account_ids is deprecated` | The source stack still uses the deprecated variable | Move each environment to `destination_environments` ([Migration](../infra/README.md#migration)) |
| `With pipeline_account_ids set, enable_s3_import_trigger must be false and import_schedule_expression null` | Automatic imports would bypass the approval and throttle the pipeline's importer call | Turn the triggers off in pipeline environments |
| Apply fails replacing the mapping table (deletion protection) | The DynamoDB mapping table name now includes `target_env` | Set `mapping_table_name = "<prefix>-flow-mappings"` to keep the table |
| `The inline buildspec is ... characters` | `promote.py` and `connect_template.py` grew past the 20,000-character check | Shrink them, or deliver them as an S3 object whose SHA-256 the buildspec verifies |
