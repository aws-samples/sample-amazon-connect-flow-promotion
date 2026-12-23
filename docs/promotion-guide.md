# Promoting Amazon Connect flows, modules and views

This guide explains how the exporter and importer Lambdas promote three kinds of
Connect resources between instances, and how to trigger each path - one resource
at a time (**single**) or everything at once (**bulk**). The scenarios in
[Tested scenarios](#3-tested-scenarios) were run against real Connect instances.

```
 SOURCE instance --(CloudTrail)--> EventBridge --> EXPORTER --> S3 --> IMPORTER --> TARGET instance
```

![Core export and import flow](images/architecture-core-flow.svg)

The full picture, including the optional pipeline and the account boundaries, is in
[architecture.md](architecture.md). The image shows the core flow; the Mermaid diagrams there show
the current detail.

| Resource | Connect name | S3 folder written by the exporter |
|---|---|---|
| Contact flow | `contact_flow` | `connect-exports/contact-flows/<source_env>/<instance-id>/` |
| Flow module | `contact_flow_module` | `connect-exports/contact-flow-modules/<source_env>/<instance-id>/` |
| View | `view` | `connect-exports/views/<source_env>/<instance-id>/` |

## 1. Export (source side)

| You want to export | Do this | Result |
|---|---|---|
| **One flow** | Create it, or save/publish an edit, in the **source** instance | That flow is exported |
| **One module** | Create it, or save/publish an edit | That module is exported |
| **One view** | Create or publish it | That view is exported |
| **All flows** | Publish a flow named `rd-flow-bulk` | Every flow is exported (the trigger itself never is) |
| **All modules** | Publish a module named `rd-module-bulk` | Every module is exported |
| **All views** | Publish a view named `rd-view-bulk` | Every customer-managed view is exported |
| **Several types, on demand** | Invoke the exporter with `{"action":"bulk_export","resource_types":["contact_flow_module","view","contact_flow"],"instance_id":"<source instance id>"}` | Every resource of those types, in that order |
| **Everything, on a schedule** | `reconcile_schedule_expression` in the source stack (default `rate(1 day)`) | A bulk export of modules, views and flows (see [Reconciliation](#reconciliation)) |

The trigger names are configurable (`bulk_trigger_names` in the source stack).

How a single export happens: Connect records the API call in **CloudTrail** ->
an **EventBridge** rule (scoped to the source instance only) invokes the exporter
-> the exporter reads the resource with the Connect *Describe* API and rewrites
every reference to another resource into a portable placeholder -> the template
is written to S3 as `<name>_<timestamp>.json` -> older exports of the same resource move to
`archive/superseded/YYYY/MM/DD/<key>` -> the template is committed to Git.

**The current state is exported, not the event.** The event only says which resource changed.
The exporter calls Describe on the bare resource ID and never uses the request content recorded by
CloudTrail, so late, retried or reordered events all converge on the resource's current state.
Describe on the bare ID returns the **published** content once a resource has been published; a
draft saved on top of it is not exported. A resource that was never published exports its saved
content with `status: SAVED`, which the importer and the pipeline refuse unless you allow it
([Unpublished templates](#unpublished-templates)).

Notes

* CloudTrail to EventBridge delivery takes from tens of seconds to a few minutes.
* Calls that Connect *rejects* (invalid content, access denied) are also recorded
  by CloudTrail. The EventBridge rule ignores events with an `errorCode`, and the
  exporter skips them if they arrive anyway.
* Only the source instance is watched. Imports into the target never re-trigger an export.
* **Git publishing is required by default** (`git_publish_required`, exporter
  `GIT_PUBLISH_REQUIRED=true`). S3 is written first. If a configured publisher (CodeCommit or
  Bitbucket) then fails, the export raises `GitPublishError`: Lambda retries the event
  asynchronously, then the DLQ keeps it and the `GitPublishFailures` alarm fires. A Bitbucket
  CAPTCHA lockout never raises, because retries extend the lockout.
* A single export's commit carries `Changed-by: <CloudTrail userIdentity ARN>` and
  `Event-id: <CloudTrail eventID>` trailers
  (`git log --format='%(trailers:key=Changed-by)'`). Bulk exports have no author and no trailers.

### Bulk export

* A bulk run exports each resource on its own; one failure is recorded and the rest continue.
* It watches the Lambda deadline. Near the timeout it stops, returns `incomplete: true` (HTTP 207)
  and, with `bulk_export_continuation` (default `true`), re-invokes itself asynchronously to resume
  after the last resource. A chain stops after 50 rounds, or when a round made no progress. When an
  incomplete run cannot schedule its continuation, the exporter reports the `BulkExportIncomplete`
  metric and its alarm fires.
* `manifest.json` and deletion mirroring run only in the invocation that finishes a type's whole
  inventory. Deletion mirroring removes files only from `contact-flows/`, `contact-flow-modules/`
  and `views/`; it never touches `releases/` or any other file in the repository.
* A `bulk_export` request must name the source instance in `instance_id`, or the exporter must have
  `CONNECT_INSTANCE_ID`. When both are set they must match.

### Reconciliation

The source stack's rule `<prefix>-<source_env>-reconcile` invokes the exporter on
`reconcile_schedule_expression` (default `rate(1 day)`; `null` disables it) with
`{"action": "bulk_export", "resource_types": ["contact_flow_module", "view", "contact_flow"]}`.
It re-exports the instance's current state, so S3, Git and `manifest.json` converge after a change
event was lost (no trail, a CloudTrail delivery gap, an event that exhausted its retries). Unchanged
resources make no commit.

The payload has no `instance_id`, so the exporter uses `CONNECT_INSTANCE_ID`, which the source stack
sets to the source instance ([infra/README.md](../infra/README.md#notes-and-decisions)).

### What a template looks like

A flow that invokes a module is committed to Git like this (template schema v2). The module's real ID
is replaced by a placeholder made from the resource type and its *name*:

```json
{
  "schema_version": 2,
  "resource_name": "demo-flow-uses-module",
  "resource_type": "contact_flow",
  "type": "CONTACT_FLOW",
  "status": "PUBLISHED",
  "description": "",
  "references": {
    "${contact_flow_module_ZGVtby1tb2R1bGU_eq_}": { "type": "contact_flow_module", "name": "demo-module" }
  },
  "content": {
    "Actions": [ { "Type": "InvokeFlowModule",
                   "Parameters": { "FlowModuleId": "${contact_flow_module_ZGVtby1tb2R1bGU_eq_}" } } ]
  }
}
```

The text after the type is the resource name, base64-encoded with `=`, `+` and `/` written as
`_eq_`, `_plus_` and `_slash_`. Names - not IDs - are what exist in both instances, so the importer
can look each one up in the target.

| Field | Meaning |
|---|---|
| `schema_version` | `2`. Templates without the field are schema 1. The importer and `promote.py` read 1 and 2 and reject newer versions |
| `type` | the specific `ContactFlowType` (`CONTACT_FLOW`, `CUSTOMER_QUEUE`, ...), `CONTACT_FLOW_MODULE` or `VIEW` |
| `status` | `PUBLISHED`, or `SAVED` for a resource that was never published. A template without `status` counts as published |
| `references` | every placeholder in the template, decoded to `{type, name}`, so a Git diff or a review shows what the template points at |
| `module_settings`, `external_invocation_configuration` | modules only, when present |

The S3 object (the system of record) holds the same template plus `event_name`, `instance_id`,
`resource_id`, `exported_at`, `arn_substitutions`, `content_source` (`describe_api`),
`contact_flow_type` and three audit fields: `changed_by` (the CloudTrail `userIdentity` ARN),
`source_event_time` and `source_event_id`. Bulk exports leave the audit fields empty.

## 2. Import (destination side)

All imports run the same engine: read templates from S3, build a **dependency
graph** (modules and views before the flows that use them), create empty **stubs**
for anything that does not exist yet, **resolve** every placeholder to the real
target ARN/ID, then create, update or leave each resource unchanged. Pipeline and API imports
also run a [preflight](#preflight) before any change and [roll back](#rollback) on failure; batch
and S3-triggered imports do neither.

| You want to import | Invoke the importer with |
|---|---|
| **One resource, any type, by name** | `{"source_env":"dev01","flow_names":["demo-view"],"change_id":"CHG-1"}` |
| **Several named resources** | `{"source_env":"dev01","flow_names":["demo-module","demo-flow"]}` |
| **Exact objects** (what the pipeline sends) | `{"source_env":"dev01","keys":["connect-exports/contact-flows/dev01/<instance-id>/demo-flow_20250101T120000Z.json"]}` |
| **A plan only** (read-only) | add `"mode":"plan"` to any of the above |
| **Everything** (flows + modules + views, one dependency graph) | `{"action":"batch_import","source_env":"dev01","max_flows":100}` |
| **Only views** | `{"action":"batch_import","source_env":"dev01","flow_prefix":"connect-exports/views/dev01/"}` |
| **Only modules** | `{"action":"batch_import","source_env":"dev01","flow_prefix":"connect-exports/contact-flow-modules/dev01/"}` |
| **Only flows** | `{"action":"batch_import","source_env":"dev01","flow_prefix":"connect-exports/contact-flows/dev01/"}` |
| **Every new export, automatically** | `enable_s3_import_trigger = true` (S3 event -> importer) |
| **On a schedule** | `import_schedule_expression = "rate(1 day)"` |

```bash
aws lambda invoke --function-name "$(terraform output -raw importer_function_name)" \
  --cli-binary-format raw-in-base64-out \
  --payload '{"source_env":"dev01","flow_names":["demo-view"]}' out.json && cat out.json
```

Names that have no export are reported as `skipped: no export found` (HTTP 404 if
none were found) instead of failing the call. `max_flows` caps a batch (default 100, at most 500).

### Request fields

The request is a trust boundary: anyone allowed to invoke the importer can send one. Invalid
requests get HTTP 400 before anything is read.

| Field | Used by | Rules |
|---|---|---|
| `source_env` | all | `^[A-Za-z0-9._-]{1,64}$`; default: the importer's `SOURCE_ENV` |
| `bucket` | all | optional; must equal the importer's `S3_BUCKET` |
| `flow_names` | API | list of resource names, at most 500. Not together with `keys` |
| `keys` | API | exact object keys, at most 500. Each must end with `.json`, contain no `..` and start with `connect-exports/` or `plans/`. Not together with `flow_names` |
| `flow_prefix` | API, batch | must start with `connect-exports/` or `plans/` and contain no `..` |
| `change_id` | all | at most 128 printable characters; recorded in the results, logs, SNS summary and version descriptions |
| `mode` | API, batch | `apply` (default) or `plan` |
| `rollback_on_failure` | API | boolean; default: the importer's `ROLLBACK_ON_FAILURE` (stack default `true`) |
| `action`, `max_flows`, `max_passes` | batch | `batch_import`; default 100 (at most 500); default 5 |

### Response

`{"statusCode": ..., "body": {...}}`. Every body has `imported`, `unchanged`, `failed`, `skipped`,
`rolled_back`, `results`, `mode`, `change_id` and `trigger`.

| Field | Mode | Meaning |
|---|---|---|
| `imported` | both | resources created or updated. Resources whose content already matched are **not** counted here |
| `unchanged` | both | resources whose resolved content equals the target's published content: nothing written, no version, no Git push |
| `failed`, `skipped`, `rolled_back` | both | counts of those row statuses |
| `results` | both | one row per resource (see the statuses below) |
| `plan` | plan | `{create, update, unchanged, unresolved}` |
| `order`, `cycles` | both | import order and dependency cycles |
| `passes`, `max_passes`, `stopped_early` | apply | multi-pass loop; `stopped_early` when a pass made no progress or time ran out |
| `time_budget_exhausted`, `pending` | apply | resources not started before the time reserve; re-invoke with their `keys` |
| `archived`, `archived_superseded` | apply | imported objects archived, and older versions of them |
| `leftover_stubs` | apply | stubs whose content never imported |
| `preflight` | apply | `{passed, unresolved}`, or `null` when no preflight ran |
| `rollback`, `rollback_results` | apply | whether a rollback ran, and one row per restored resource (`restored` or `restore_failed`) |
| `release` | apply | one row per alias move (`released`, `release_failed`, `release_reverted`), or `null` |
| `listing_truncated` | apply | a listing stopped at `LIST_MAX_OBJECTS` (default 100,000 objects) |
| `resolution` | apply | dummies per token and listing failures |

| Row status | Meaning |
|---|---|
| `created` | the resource did not exist before this run and was created (including a stub created in pass 1 and filled in a later pass) |
| `updated` | an existing resource was overwritten |
| `unchanged` | content already equal; nothing written |
| `failed` | not imported; `error` (and `unresolved`) say why |
| `skipped` | not found, superseded by a newer export, or unpublished |
| `rolled_back` | was updated, then restored by the rollback |
| `planned` | plan mode: would be created, updated or left unchanged (`action`) |

HTTP status: **200** when nothing failed, was skipped or rolled back and no release failed;
**207** otherwise; **400** for an invalid request; **404** when none of the requested names has an
export; **500** when `TARGET_INSTANCE_ID`, `TARGET_ENV` or (for API and batch imports) `S3_BUCKET` is
not set.

### Plan mode

`"mode": "plan"` loads and orders the documents and resolves every placeholder against the live
target, using only `List*` and `Describe*` calls. It creates no stubs and writes nothing to Connect,
S3, the mapping store or SNS. Each row has an `action` (`create`, `update`, `unchanged`), the decoded
`unresolved` references, and a `changes` summary (`actions_added`, `actions_removed`,
`actions_changed`; views report `template_changed`). A row with an unresolved reference has status
`failed`. Resources of the same request that do not exist in the target yet count as resolvable,
because the apply creates them.

### Preflight

An API apply (`flow_names` or `keys`) with `PREFLIGHT=true` (default) runs the plan first. If any
reference cannot be resolved, every resource of the request fails with
`preflight: unresolved reference(s) ...; nothing was changed`, and nothing is created or updated.
`FORCE_IMPORT_WITH_DUMMIES=true` lets the import continue with dummies instead. If the planner itself
fails, the preflight also fails closed. Batch and S3-triggered imports have no preflight.

### Rollback

An API apply with `rollback_on_failure` (default `true`; the pipeline sends `ATOMIC`) journals the
state of every resource that existed before the run, before overwriting it. If any resource fails, or
the time budget runs out, the importer writes the journal back with the update APIs, newest first.
Those rows become `rolled_back`; the response has `rollback: true` and `rollback_results`, and the
release alias and archiving are skipped.

* Resources the run **created** are kept, with a note on the row. The restored resources no longer
  reference them, and deleting them could break a flow someone else pointed at them.
* Connect cannot unpublish. A resource that was only `SAVED` before the run gets its previous content
  back as published content (note on the row).
* If the current state of a resource cannot be read, it is failed instead of overwritten, so a
  rollback can always restore what it changed.
* The run stops starting new resources when less than 30 s + 2 s x (journal size + 1) is left, so
  the restore finishes before the Lambda timeout.
* A restore that fails is reported (`restore_failed`) and logged with the version that holds the
  previous content; restore that resource by hand.
* Batch and S3-triggered imports never roll back.

### Unchanged detection

Before overwriting an existing resource, the importer compares the resolved content (for modules
also `Settings` and the description; for views `Template` and `Actions`) with the target's current
published content. If they are equal, the row is `unchanged`: no update, no version, no Git push. A
target that is only `SAVED` is never unchanged, because the update publishes it.

### Version before update

With `CREATE_VERSION_BEFORE_UPDATE=true` (default), the importer publishes a Connect version of each
existing flow, module and view before it overwrites it, with the description
`Before promotion <change_id>`. The row reports it as `previous_version`. This is best effort: a
failure (quota, permission, a never-published flow) is a warning and the update goes ahead. The
rollback uses the journal, not this version; the version is your manual way back. Every version
counts against Connect's per-resource version quota.

### Release aliases

Set `release_alias_name` (for example `live`) in the destination stack to turn this on. After an
apply that ends without failures, skips or rollback, the importer does this for every flow and module
of the run with status `created`, `updated` or `unchanged`:

1. publishes a new version (`Release live <change_id>`);
2. creates the alias `live` on that version, or moves the existing alias to it.

On the first failure, every alias this call already moved goes back to its previous version, the
remaining rows are reported `release_failed`, and the response is 207. An alias created by the
failed call is kept: nothing references it yet. Views have versions but no aliases, so they are not
released.

**One-step cutover and rollback.** Point the entry points of your contact center at the alias
instead of the flow:

* In the Amazon Connect admin website, choose the flow **and its alias `live`** for each phone
  number, queue (customer queue, whisper and hold flows) and quick connect.
* In API calls and infrastructure code, use the qualified ID or ARN `<flow-id-or-arn>:<alias-id>`.
  Find the alias ID with `aws connect list-contact-flow-aliases --instance-id <id> --contact-flow-id <flow-id>`.

A release then moves every entry point to the promoted version in one alias update per flow.
To roll back, point the alias at the version it had before (the release row's `previous_version`):

```bash
aws connect update-contact-flow-alias --instance-id <id> --contact-flow-id <flow-id> \
  --alias-id <alias-id> --contact-flow-version <previous version>
```

The alias pins the content of the flow it names. References inside that content still follow the
latest published content of the referenced resource: the importer resolves module calls to
`<module-id>:$LATEST` and transfers to the unqualified flow ARN. See
[Flow versioning and aliasing](https://docs.aws.amazon.com/connect/latest/adminguide/flows-versions-aliases.html)
in the Amazon Connect Administrator Guide.

### Unpublished templates

Templates with `status: SAVED` are skipped (`unpublished in source (status SAVED)`) unless the
importer has `IMPORT_UNPUBLISHED=true` (`import_unpublished` in the destination stack). The setting is
an environment variable only, so an invoker cannot switch it on per request. The pipeline refuses
them earlier unless the environment sets `allow_unpublished`.

### Which version of a resource is imported

The exporter writes one object per save, so a prefix can hold several versions of one resource.

* Every listing pages through the whole prefix, up to `LIST_MAX_OBJECTS` (default 100,000) objects.
  When the cap is hit, the importer logs an error and sets `listing_truncated: true`.
* A listing keeps the newest object per resource (timestamp suffix, then `LastModified`). Versions
  are matched with the exporter's file-name rules (`connect_template.name_match_key`), so names
  with brackets, spaces or other characters the S3 key replaces still match.
* An S3 event for an older save is skipped when a newer save of the same resource exists. Events for
  another bucket than `S3_BUCKET`, and for objects under `plans/`, are ignored.
* With `ARCHIVE_AFTER_IMPORT=true`, an imported object moves to `archive/imported/YYYY/MM/DD/<key>`,
  and every **older** version of the same resource moves to `archive/superseded/YYYY/MM/DD/<key>`
  first. Newer versions are never touched. Nothing is archived in plan mode, after a rollback, or
  under `plans/`. If an older version cannot be moved, the imported object stays too, so the next run
  re-imports the newest content instead of an older save. The destination stack turns archiving on
  only when the importer owns its import bucket (`archive_after_import = null` follows
  `create_import_bucket`); a shared source bucket is read-only for importers.

### Mapping overrides

Overrides in the mapping store map `(token, name)` to a target value. An override ARN is used only
when its partition and Region are the target's, its account is the target account or is listed in
`allowed_override_accounts`, and, for an instance-scoped Connect ARN, it names the target instance.
Anything else is ignored with a warning, and the normal unresolved handling applies. AWS-managed
view ARNs (account `aws`) are allowed.

After each flow import, the importer records `source flow ID -> target flow ARN` under the token
`contact_flow_id`, apart from operators' `contact_flow` overrides. Before using such a record, or a
UUID-keyed `contact_flow` entry, the importer checks that the target flow still exists.

## 2b. Promoting through a pipeline (recommended for separate environments)

When each environment is its own account, the source account should not be able to reach the
others. Instead, the exports are kept in a **repository**, and a **pipeline** per environment
delivers only what you choose, using that environment's own role.

```
Exporter --> S3 (system of record)
   \-----> CodeCommit --(Source)--> Plan --> [Approve] --(Promote)--> env account:
                                                                  promotion role -> import bucket -> importer -> Connect
```

| Stack | Folder | Role in this model |
|---|---|---|
| Source | `infra/source` (`enable_codecommit = true`) | creates the CodeCommit repo and gives the **exporter** the repository name and IAM permissions; the exporter commits each export itself (`codecommit_publisher.py`, next to `bitbucket_publisher.py`) |
| Pipeline | `infra/pipeline` | one CodePipeline + CodeBuild per environment; Plan stage; approval gate; promotions table; no push trigger |
| Destination | `infra/destination` (`create_import_bucket = true`, `pipeline_account_ids = [...]`) | the environment's own import bucket, importer and **promotion role** |

**Start a promotion** - the pipeline variables say exactly what ships:

```bash
aws codepipeline start-pipeline-execution --name connect-flows-promote-staging \
  --variables name=RESOURCES,value='Main IVR,Greeting module,Agent view' \
              name=CHANGE_ID,value=CHG0001 \
              name=INCLUDE_DEPENDENCIES,value=true
```

| Variable | Default | Meaning |
|---|---|---|
| `RESOURCES` | `none` | names exactly as shown in Connect, comma separated, or `ALL` |
| `RELEASE` | `none` | name of a release manifest `releases/<RELEASE>.json` in the repository. Exactly one of `RESOURCES` and `RELEASE` must be set; the other stays `none` |
| `CHANGE_ID` | `n/a` | ticket reference; recorded by the importer, in its notification, in version descriptions and in the promotions table. Default: the release's `change_id` |
| `DRY_RUN` | `false` | `true` lists the selection and its dependencies only: no AWS call, nothing delivered, order gate and approval not checked |
| `INCLUDE_DEPENDENCIES` | `false` | `true` also ships the modules/views/flows the selection references. A release manifest's `include_dependencies` wins |
| `ATOMIC` | `true` | `true`: any failure rolls back every change of the run (`rollback_on_failure`). `false`: keep what succeeded and continue pending resources |

Boolean variables accept only `true` or `false`; anything else fails the build, so a typo can never
turn a dry run into a promotion.

**Release manifests** let every environment receive the same set. Commit
`releases/<name>.json` (name `^[A-Za-z0-9._-]{1,100}$`) to the export repository:

```json
{"resources": ["Main IVR", "Greeting module"], "change_id": "CHG0001", "include_dependencies": true, "description": "Spring release"}
```

Only `resources` is required; unknown fields fail the build. Pin the execution to the commit that the
previous environment got, so the templates are identical:

```bash
aws codepipeline start-pipeline-execution --name connect-flows-promote-prod \
  --source-revisions actionName=Source,revisionType=COMMIT_ID,revisionValue=<commit sha> \
  --variables name=RELEASE,value=spring-release
```

What happens

1. **Source** reads the branch HEAD, or the pinned commit.
2. **Plan** checks the [order gate](#governance), delivers the selection under
   `plans/<execution id>/connect-exports/...` in the import bucket, and runs the importer in plan
   mode with the exact keys. The build log shows one line per resource (create, update, unchanged,
   UNRESOLVED) with the block changes and references. The stage fails on any unresolved reference;
   nothing has changed in the target. `plans/` expires after `plan_retention_days` (default 7).
3. **Approve** (on by default) shows the environment, account, Region, commit, `ATOMIC` and a plan
   summary of at most 300 characters, and links to the Plan build. Rejecting stops everything.
4. **Promote** checks the order gate and the approver, delivers the selection under
   `connect-exports/...`, and invokes the importer once with the exact keys (so a flow and its
   module are resolved together). When the importer is busy (`TooManyRequestsException`),
   `promote.py` retries with backoff for about 10 minutes. With `ATOMIC=false`, resources the
   importer left `pending` (time budget) are sent again, up to 5 more invocations.
5. After a fully successful import, each template is recorded in the promotions table.

The Promote build fails when any resource is `failed`, `skipped` or `rolled_back`, when anything is
still pending, when a release alias did not move (`release_failed` or `release_reverted`), or when
the importer answers anything but 200. `unchanged` counts as success. The templates then stay in the
import bucket for a retry.

### Governance

| Control | Setting | Behaviour |
|---|---|---|
| Promotions table | always | `<prefix>-promotions` keeps, per environment and resource, the last template promoted there: SHA-256 of the Git document, commit, change, execution, approver and time |
| Order gate | `promote_after = "<env>"` | every selected template must have been promoted to `<env>` with the same SHA-256. The error lists what was never promoted there and what differs (with that environment's commit) |
| Distinct approver | `require_distinct_approver = true` | the person who started the execution cannot approve it |
| Approver policy | output `approver_policy_arns` | approve or reject only that pipeline's Approve action, and read its plan |
| Unpublished templates | `allow_unpublished = false` | `status: SAVED` templates are refused before anything is delivered |
| Audit identity | always | the promotion role session carries `SourceIdentity` `pipeline-<execution id>` (or `manual-<caller>`), visible in the target account's CloudTrail |

Why it is safe

* **No cross-environment access.** The source account holds no access to any environment. Each
  environment's promotion role trusts exactly one role ARN per listed pipeline account
  (`<prefix>-<env>-promote-codebuild`, or `pipeline_role_name`), and can only list and write that
  environment's import bucket (`connect-exports/` and `plans/`) and invoke its importer.
* **Nothing ships by accident.** Pipelines never start from a push; selection is mandatory; the
  approver sees the plan before anything changes.
* **No half-done promotion.** The preflight changes nothing when a reference is unresolved, and with
  `ATOMIC=true` a failed import restores what it changed (see [Rollback](#rollback) for the limits).
* **Audit.** Git history = versions, with the author in `Changed-by`; pipeline history and the
  promotions table = who promoted and approved what, where, when; `change_id` reaches the importer's
  logs, SNS summary and version descriptions; `SourceIdentity` names the execution in the target's
  CloudTrail.
* **Per-environment differences** (Lambda ARNs, queues, numbers that differ between
  environments) belong in each environment's mapping store; templates only carry names.
* **Fixed logic.** The buildspec embeds `promote.py` and `connect_template.py`; the repository
  content cannot change them.

**Known limit.** Anyone allowed to call `codebuild:StartBuild` on the promote project can override
its environment variables and skip the approval. Deny `codebuild:StartBuild` to people with an SCP or
a permissions boundary.

Using Bitbucket instead (or as well)? The exporter's Bitbucket publisher works exactly as before and
both Git targets can be on at once. For GitLab / GitHub, run `infra/scripts/promote.py` from your own
pipeline against a checkout of your repository, with `lambdas/shared/connect_template.py` next to it.
The destination stack and promotion role are the same; set `pipeline_role_name` to your CI role's
name.

## 3. Tested scenarios

Each scenario below was run end to end against real Connect instances. Use them as a checklist
after changing the code.

| Scenario | Expected behaviour |
|---|---|
| Create / edit one flow, module or view in the source | one template exported; one commit (none if the content is unchanged) |
| Publish `rd-flow-bulk` / `rd-module-bulk` / `rd-view-bulk` | every resource of that type exported, the trigger itself never; `manifest.json` written; unchanged resources make no commits |
| Delete a resource in the source, then run a bulk export | its file is removed from the repository (`mirror deletions` commit); the target is not touched |
| Rejected Connect API call (invalid content) | not delivered to the exporter |
| Import one view, one module or one flow by name | created (or updated) in the target |
| Flow with a Show view block / an `InvokeFlowModule` block | view / module imported first; the block points at the **target** resource |
| Unknown name | reported as `skipped` (HTTP 404); nothing fails |
| Bulk import of views only, modules only, everything | one dependency graph per run; failures stay in the bucket |
| New export with `enable_s3_import_trigger = true` | imported automatically within about a minute |
| Pipeline dry run | plan and dependencies printed; nothing delivered |
| Pipeline with `INCLUDE_DEPENDENCIES=true` | referenced modules, views and flows added automatically and imported together |
| Pipeline with an unknown name / rejected approval | build fails before delivery / Promote stage never runs |
| [Complex flow example](../examples/complex-flow) (35 blocks, 10 reference types) | every reference in the target points at target resources (Lambda name swapped `dev01-` -> `test01-`), no placeholders left |

The behaviour below is covered by the unit tests (`lambdas/*/src/tests`, `lambdas/shared/tests`,
`infra/scripts/test_promote.py`). Run these scenarios against your own instances after you deploy.

| Scenario | Expected behaviour |
|---|---|
| Event delivered late or twice | the export is the resource's current state; a never-published resource exports as `SAVED` |
| Git publish fails | S3 written; invocation fails (`GitPublishError`), retried, then DLQ and alarm |
| Bulk export of a large instance | `incomplete: true`, continuation, manifest and mirroring only at the end |
| Import the same resource twice | second run `unchanged`: no write, no version |
| API import with an unresolved queue | preflight fails every resource; nothing changed |
| API import where the second of two resources fails | the first is `rolled_back` to its previous content |
| Release alias set, clean import | alias moved to a new version for each flow and module |
| `plan` mode | rows with `action`; no stub, no write |
| Pipeline with `promote_after` and a changed template | Plan fails on the order gate |
| Pipeline with `require_distinct_approver` and self-approval | Promote fails before delivery |
| `status: SAVED` template | refused by `promote.py` and skipped by the importer unless allowed |

## 4. Things worth knowing

* **Missing dependencies fail loudly.** The AWS sample flow *Sample Lambda
  integration* calls a Lambda function `state-lookup`. If that function does not exist
  in the target account the import fails with
  `unresolved reference(s): ['lambda:state-lookup']` and the flow is left in S3. Through the
  pipeline or an API import, the preflight stops the whole set first and nothing is changed. A batch
  or S3-triggered import has no preflight: other resources of the same run are still imported, and
  stubs it created for resources that then failed stay (reported as `leftover_stubs`). Deploy the
  dependency (or provide a mapping override) and re-run.
* **Event-hook targets.** `UpdateContactEventHooks` children such as `DisconnectAgentUI`
  can point at a *contact flow*, not only a view. The importer trusts the type recorded
  from the real ARN unless there is evidence for a view (`useSetEventHook`, a customer view
  of that name, or an AWS-managed view name).
* **AWS-managed views** (`detail`, `form`, `list`, ...) exist in every instance and are
  referenced by a regional AWS ARN, so they are never exported or created.
* **S3 notifications are not instant to configure.** After enabling
  `enable_s3_import_trigger`, wait a few minutes before expecting the first auto import.
* **Cross-account / cross-region.** S3 events cannot invoke a Lambda in another account
  or region; use the schedule or invoke the importer yourself (see [infra/README.md](../infra/README.md)).
* **Deletions are not promoted.** Deleting a resource in the source removes its file from the
  repository on the next bulk export, but the importer never deletes anything in a target -
  retire resources there deliberately.
* **Connect versions add up.** Version-before-update and release aliases each publish a version per
  changed resource and promotion. Check the Amazon Connect quotas in the Service Quotas console for
  your Region, and turn `create_version_before_update` off if you do not need the snapshots.
* **Diagnostics.** Exporter and importer log to CloudWatch (`/aws/lambda/<prefix>-<env>-flow-exporter`
  and `-flow-importer`); failed async invocations land in each function's DLQ; the alarms in
  [infra/README.md](../infra/README.md#alarms) notify `<prefix>-<env>-alarms`.

## 5. Creating test resources

A minimal **view** (the `Template` is a JSON *string*; component types must be valid,
for example `Container`, `Card`, `Button`):

```bash
cat > view.json <<'EOF2'
{"Template": "{\"Head\":{\"Title\":\"DemoCards\",\"Configuration\":{\"Layout\":{\"Columns\":[\"10\",\"2\"]}}},\"Body\":[{\"_id\":\"button\",\"Type\":\"Button\",\"Props\":{\"Action\":\"Skip\"},\"Content\":[\"Skip\"]}]}",
 "Actions": ["Skip"]}
EOF2
aws connect create-view --instance-id "$SRC" --name demo-view --status PUBLISHED --content file://view.json
```

A flow that shows it uses a `ShowView` block whose `ViewResource.Id` is the view ARN with a
version (`...:view/<id>:$LATEST`) and needs these error transitions: `NoMatchingCondition`,
`NoMatchingError` and `TimeLimitExceeded`. See the AWS documentation on custom views for the
full component list.
