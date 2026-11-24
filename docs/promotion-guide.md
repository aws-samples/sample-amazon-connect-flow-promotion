# Promoting Amazon Connect flows, modules and views

This guide explains how the exporter and importer Lambdas promote three kinds of
Connect resources between instances, and how to trigger each path - one resource
at a time (**single**) or everything at once (**bulk**). Every path below was run
against real Connect instances.

```
 SOURCE instance --(CloudTrail)--> EventBridge --> EXPORTER --> S3 --> IMPORTER --> TARGET instance
```

![Core export and import flow](images/architecture-core-flow.svg)

The full picture, including the optional pipeline and the account boundaries, is in
[architecture.md](architecture.md).

| Resource | Connect name | S3 folder written by the exporter |
|---|---|---|
| Contact flow | `contact_flow` | `connect-exports/contact-flows/<source_env>/<instance-id>/` |
| Flow module | `contact_flow_module` | `connect-exports/contact-flow-modules/<source_env>/<instance-id>/` |
| View | `view` | `connect-exports/views/<source_env>/<instance-id>/` |

## 1. Export (source side)

| You want to export | Do this in the **source** instance | Result |
|---|---|---|
| **One flow** | Create it, or save/publish an edit | That flow is exported |
| **One module** | Create it, or save/publish an edit | That module is exported |
| **One view** | Create or publish it | That view is exported |
| **All flows** | Publish a flow named `rd-flow-bulk` | Every flow is exported (the trigger itself never is) |
| **All modules** | Publish a module named `rd-module-bulk` | Every module is exported |
| **All views** | Publish a view named `rd-view-bulk` | Every customer-managed view is exported |

The trigger names are configurable (`bulk_trigger_names` in the source stack).

How a single export happens: Connect records the API call in **CloudTrail** ->
an **EventBridge** rule (scoped to the source instance only) invokes the exporter
-> the exporter reads the resource with the Connect *Describe* API and rewrites
every reference to another resource into a portable placeholder -> the template
is written to S3 as `<name>_<timestamp>.json`.

Notes

* CloudTrail to EventBridge delivery takes from tens of seconds to a few minutes.
* Calls that Connect *rejects* (invalid content, access denied) are also recorded
  by CloudTrail. The EventBridge rule ignores events with an `errorCode`, and the
  exporter skips them if they arrive anyway.
* Only the source instance is watched. Imports into the target never re-trigger an export.

### What a template looks like

A flow that invokes a module is exported like this - the module's real ID is
replaced by a placeholder made from the resource type and its *name*:

```json
{
  "resource_type": "contact_flow",
  "resource_name": "demo-flow-uses-module",
  "arn_substitutions": { "contact_flow_module": 1 },
  "content": {
    "Actions": [ { "Type": "InvokeFlowModule",
                   "Parameters": { "FlowModuleId": "${contact_flow_module_ZGVtby1tb2R1bGU_eq_}" } } ]
  }
}
```

The text after the type is the resource name, base64url-encoded. Names - not IDs -
are what exist in both instances, so the importer can look each one up in the target.

## 2. Import (destination side)

All imports run the same engine: read templates from S3, build a **dependency
graph** (modules and views before the flows that use them), create empty **stubs**
for anything that does not exist yet, **resolve** every placeholder to the real
target ARN/ID, then create or update the resource. Successful objects are moved
to `archive/`; failed ones stay put and are retried on the next run.

| You want to import | Invoke the importer with | 
|---|---|
| **One resource, any type, by name** | `{"source_env":"dev01","flow_names":["demo-view"],"change_id":"CHG-1"}` |
| **Several named resources** | `{"source_env":"dev01","flow_names":["demo-module","demo-flow"]}` |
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
none were found) instead of failing the call. `max_flows` caps a batch (default 100).

## 2b. Promoting through a pipeline (recommended for separate environments)

When each environment is its own account, the source account should not be able to reach the
others. Instead, the exports are kept in a **repository**, and a **pipeline** per environment
delivers only what you choose, using that environment's own role.

```
Exporter --> S3 (system of record)
   \-----> CodeCommit --(Source)--> [Approve] --(Promote)--> env account:
                                                                  promotion role -> import bucket -> importer -> Connect
```

| Stack | Folder | Role in this model |
|---|---|---|
| Source | `infra/source` (`enable_codecommit = true`) | creates the CodeCommit repo and gives the **exporter** the repository name and IAM permissions; the exporter commits each export itself (`codecommit_publisher.py`, next to `bitbucket_publisher.py`) |
| Pipeline | `infra/pipeline` | one CodePipeline + CodeBuild per environment; approval gate; no push trigger |
| Destination | `infra/destination` (`create_import_bucket = true`, `pipeline_account_ids = [...]`) | the environment's own import bucket, importer and **promotion role** |

**Start a promotion** - the pipeline variables say exactly what ships:

```bash
aws codepipeline start-pipeline-execution --name connect-flows-promote-staging \
  --variables name=RESOURCES,value='Main IVR,Greeting module,Agent view' \
              name=CHANGE_ID,value=CHG0001 \
              name=INCLUDE_DEPENDENCIES,value=true
```

| Variable | Meaning |
|---|---|
| `RESOURCES` | names exactly as shown in Connect, comma separated, or `ALL`. **Required**: an empty selection fails |
| `CHANGE_ID` | ticket reference; recorded by the importer and in its notification |
| `DRY_RUN` | `true` prints the plan (and the dependencies it found) and delivers nothing |
| `INCLUDE_DEPENDENCIES` | `true` also ships the modules/views/flows the selection references. Default `false`: you ship exactly what you approved |

What happens: **Source** reads the exact commit; **Approve** (on by default) shows the
resources, environment, change ID and commit - rejecting stops everything; **Promote** runs
[`infra/scripts/promote.py`](../infra/scripts/promote.py) in CodeBuild, which assumes the environment's promotion role, uploads the
selected templates to that environment's import bucket, and invokes that environment's importer
once (so a flow and its module are resolved together). The build fails if anything was not
fully imported; the templates then stay in the import bucket for a retry.

Why it is safe

* **No cross-environment access.** The source account holds no access to any environment. Each
  environment's promotion role can be assumed only by roles named `<prefix>-<env>-promote-*`
  in the listed pipeline account, and can only write that environment's import bucket and
  invoke its importer.
* **Nothing ships by accident.** Pipelines never start from a push; selection is mandatory.
* **Audit.** Git history = versions; pipeline history = who promoted what, where, when;
  `change_id` reaches the importer's logs and SNS summary.
* **Per-environment differences** (Lambda ARNs, queues, numbers that differ between
  environments) belong in each environment's mapping store; templates only carry names.

Using Bitbucket instead (or as well)? The exporter's Bitbucket publisher works exactly as before and
both Git targets can be on at once. For GitLab / GitHub, run `infra/scripts/promote.py` from your own pipeline against a checkout of your repository; the
destination stack and promotion role are the same.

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

## 4. Things worth knowing

* **Missing dependencies fail loudly.** The AWS sample flow *Sample Lambda
  integration* calls a Lambda function `state-lookup`. If that function does not exist
  in the target account the import fails with
  `unresolved reference(s): ['lambda:state-lookup']`, the flow is left in S3, and nothing
  half-built is created. Deploy the dependency (or provide a mapping override) and re-run.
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
* **Diagnostics.** Exporter and importer log to CloudWatch (`/aws/lambda/<prefix>-<env>-flow-exporter`
  and `-flow-importer`); failed async invocations land in each function's DLQ.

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
