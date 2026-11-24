# Complex flow example

`build_complex_flow.py` builds one deliberately complex inbound flow that exercises the
exporter / importer end to end: 35 blocks, 23 block types, 10 kinds of reference.

```bash
pip install boto3==1.43.121   # same pin as the Lambdas
python3 build_complex_flow.py --region us-east-1 \
  --source-instance <dev instance id> --target-instance <test instance id> \
  --source-env dev01 --target-env test01
```

It is idempotent (find by name, create or update) and creates two groups of resources:

| Group | Where | Resources | Why |
|---|---|---|---|
| Environment prerequisites | source **and** target | hours `CX Business Hours`, queues `CX Sales` / `CX Support`, user `cx.demo.agent`, task template `CX Follow-up`, Lambda `<env>-cx-customer-lookup` (associated) | environment resources: the importer resolves them by name in the target but never creates them |
| Promotable resources | source only | view `CX Customer Card`, module `CX Customer Lookup`, typed flows `CX Queue Experience` (customer queue), `CX Customer Hold`, `CX Agent Whisper`, `CX Customer Whisper`, `CX After Hours`, and **`CX Main Inbound (Complex)`** | exported, versioned in Git, promoted by the pipeline |

Before building the main flow it validates each optional block type on its own in a
throw-away flow in the **target** instance (not watched by the exporter, so nothing leaks
into the export bucket or repository) and leaves out anything Connect rejects.

## What the main flow covers

| Reference in the flow | Block | Resolved in the target by |
|---|---|---|
| module | `InvokeFlowModule` | name (promoted with the flow) |
| Lambda | `InvokeLambdaFunction` (with invocation attributes) | name with the env token swapped: `dev01-cx-customer-lookup` -> `test01-cx-customer-lookup` |
| typed flows (4) | `UpdateContactEventHooks`: CustomerQueue, CustomerHold, AgentWhisper, CustomerWhisper | name + required flow type |
| contact flow | `TransferToFlow`, `CreateTask` | name |
| hours of operation | `CheckHoursOfOperation` (`HoursOfOperationId`) | name |
| prompt | `MessageParticipant` (`PromptId`) | name |
| queues | `UpdateContactTargetQueue` (`QueueId`) | name |
| user (agent) | `UpdateContactTargetQueue` (`AgentId`) | username |
| task template | `CreateTask` (`TaskTemplateId`) | name |
| customer view / AWS-managed view | `ShowView` | name / regional AWS view ARN |

Also present: flow logging, recording, neural TTS voice, SSML, contact attributes from the
Lambda response, channel check (chat branch shows the views), A/B split, DTMF menu with
`Loop` retry, queue metric check, routing priority, callback (number + `CreateCallbackContact`),
transfer to queue, and disconnect.

## Verified

* Export: all 8 resources exported; the main flow's template holds 19 named references of
  10 kinds and **no** account-specific ARNs or UUIDs.
* Promotion (pipeline, `RESOURCES='CX Main Inbound (Complex)'`, `INCLUDE_DEPENDENCIES=true`):
  the 7 dependencies were added automatically, 8 imported, 0 failed. In the target the flow
  is ACTIVE / PUBLISHED, and every reference points at the target's own resources
  (no source instance ID, no `dev01-` Lambda, no placeholders left).

## Not covered (need extra setup)

Lex bots (`lex_bot_alias`), Connect data tables, Amazon Q / Wisdom, Bedrock agents, Cases,
evaluation forms and phone numbers are supported by the exporter/importer but are not in this
example: they need resources (a bot, a claimed number, a domain, ...) beyond a test account.

## Clean up

The script leaves the prerequisites in place. Remove them when done: the two Lambdas and the
IAM role `cx-demo-lookup-lambda-role`, and in each instance the `CX` flows, module, view, queues,
hours, task template and the user `cx.demo.agent` (or simply delete the test instances).
