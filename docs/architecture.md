# Architecture

New to the sample? Start with the usage overview
([SVG](images/how-to-use.svg), [PNG](images/how-to-use.png)): the four steps, who does each,
and the path from dev to prod.

The first diagram below shows the whole solution with AWS service icons
([SVG](images/architecture-aws-services.svg), [PNG](images/architecture-aws-services.png)).

![AWS architecture](images/architecture-aws-services.svg)

The second view is the **core export/import flow** (below).

## Core export / import flow

![Core export / import flow](images/architecture-core-flow.svg)

This view focuses on the exporter and importer without the pipeline
([SVG](images/architecture-core-flow.svg), [PNG](images/architecture-core-flow.png)). The images
show the core flow; the Mermaid diagrams below are the current detail (Plan stage, promotions
table, alarm topics, reconciliation schedule, read-only source bucket access), in editable text
form that GitHub renders.

## Components

| Stack | Folder | Owns |
|---|---|---|
| Source | `infra/source` | Source Connect instance, optional CodeCommit repo (the Exporter commits to it directly, like the Bitbucket publisher), CloudTrail trail (optional), EventBridge change rule, reconciliation schedule, Exporter Lambda (+ DLQ, logs, alarms), **export S3 bucket**, alarm topic, optional Bitbucket secret |
| Destination | `infra/destination` | Target Connect instance, Importer Lambda (+ DLQ, logs, alarms), import notification topic, alarm topic, mapping store (SSM / DynamoDB / Connect data table / S3), schedule and S3 import triggers, optional import bucket and promotion role |
| Pipeline | `infra/pipeline` | One CodePipeline + CodeBuild per environment (Source, Plan, Approve, Promote; explicit selection; assumes that environment's promotion role), promotions table, approver policies |
| Shared | `infra/modules` | `connect_instance`, `lambda_function` and `alarm_topic` building blocks |
| Shared code | `lambdas/shared` | `connect_template.py` (placeholder encoding, naming, schema, SHA-256) and `emf_metrics.py`, packaged into both Lambdas and embedded in the pipeline's buildspec |

The stacks share no state. The only links are the export bucket name (plus a bucket policy
when the destination is in another account) and, in the pipeline model, the promotion role ARN.

## Flow

The direct-read model: the importer reads the source bucket, read-only.

```mermaid
flowchart LR
  subgraph SRC["SOURCE stack (account A, region A)"]
    SC["Amazon Connect<br/>SOURCE instance"] -->|API call| CT["CloudTrail"]
    CT --> EB["EventBridge rule<br/>source instance only,<br/>ignores errorCode"]
    RS["EventBridge schedule<br/>reconcile, rate(1 day)"] -->|"bulk_export"| EX
    EB --> EX["Exporter Lambda<br/>Describe, placeholders,<br/>schema v2"]
    EX -->|"Describe* (read-only)"| SC
    EX -.->|optional| GIT["CodeCommit / Bitbucket<br/>Changed-by, Event-id"]
    EX --> DLQ1[("SQS DLQ")]
    EX -->|"PutObject, archive superseded"| S3[("S3 export bucket<br/>connect-exports/ - archive/superseded/")]
    EX -.->|"errors, DLQ, EMF metrics"| AL1["CloudWatch alarms<br/>-> SNS alarm topic (KMS)"]
  end

  subgraph DST["DESTINATION stack (account B, region B)"]
    TRG["Triggers:<br/>invoke flow_names / keys (API)<br/>invoke batch_import (bulk)<br/>EventBridge schedule<br/>S3 event (same acct+region)"] --> IM["Importer Lambda<br/>plan - preflight - stub - resolve -<br/>upsert - rollback - release"]
    IM --> TC["Amazon Connect<br/>TARGET instance"]
    IM --> SNS["SNS import summary"]
    IM <--> MAP[("Mapping store<br/>SSM / DynamoDB / S3 / data table")]
    IM --> DLQ2[("SQS DLQ")]
    IM -.->|"errors, DLQ, EMF metrics"| AL2["CloudWatch alarms<br/>-> SNS alarm topic (KMS)"]
  end

  S3 -->|"Get / List only<br/>exact importer role per env,<br/>writes denied"| IM
```

## Promotion pipeline

The pipeline model: the importer reads its own import bucket, and nothing in a target depends on
the source account.

```mermaid
flowchart LR
  subgraph SRC["SOURCE account"]
    EX["Exporter Lambda"] --> REPO[("CodeCommit repository<br/>contact-flows/ modules/ views/<br/>releases/")]
  end

  subgraph TOOL["TOOLING account (pipeline stack)"]
    SRCSTAGE["Source<br/>branch HEAD or pinned commit"] --> PLAN["Plan<br/>CodeBuild: promote.py<br/>PROMOTE_MODE=plan"]
    PLAN --> APPROVE["Approve<br/>plan summary + build link<br/>approver policy"]
    APPROVE --> PROMOTE["Promote<br/>CodeBuild: promote.py<br/>PROMOTE_MODE=apply"]
    PROMOTE -->|"PutItem own env"| PT[("DynamoDB promotions table<br/>sha256, commit, approver")]
    PT -->|"GetItem promote_after env<br/>(order gate)"| PLAN
    PT -->|"order gate"| PROMOTE
  end

  subgraph TGT["TARGET account (destination stack)"]
    ROLE["Promotion role<br/>trusts exact CodeBuild role ARN"] --> IB[("Import bucket<br/>plans/ - connect-exports/ - archive/")]
    ROLE --> IMP["Importer Lambda"]
    IB --> IMP
    IMP --> TC["Amazon Connect<br/>TARGET instance"]
    IMP --> NOTE["SNS import summary"]
  end

  REPO --> SRCSTAGE
  PLAN -->|"AssumeRole + SourceIdentity<br/>deliver plans/, invoke mode=plan"| ROLE
  PROMOTE -->|"AssumeRole + SourceIdentity<br/>deliver connect-exports/, invoke mode=apply"| ROLE
```

## Importer pipeline

```mermaid
flowchart LR
  A["1 Read<br/>newest export per name,<br/>unpublished guard"] --> B["2 Order<br/>modules, views before flows"]
  B --> P{"API apply?<br/>3 Preflight plan"}
  P -->|"unresolved"| X["fail every resource,<br/>nothing changed"]
  P -->|"clean, or batch / S3"| C["4 Stub<br/>create missing targets"]
  C --> D["5 Resolve<br/>live lookup, override, typed dummy"]
  D --> E["6 Upsert, up to 5 passes<br/>unchanged: no write<br/>update: version, journal, write"]
  E -->|"failure or time out,<br/>API with rollback"| R["7 Rollback<br/>restore journal, newest first"]
  E -->|"no failures"| L["7 Release<br/>move alias to new version"]
  L --> F["8 Finish<br/>archive imported + older versions,<br/>SNS summary, EMF metrics"]
  R --> F
```

See [promotion-guide.md](promotion-guide.md) for the triggers and payloads of every path.

## Design notes

Decisions taken, and alternatives that were not.

| Decision | Reason |
|---|---|
| No AWS Step Functions orchestration | One importer invocation per promotion keeps the rollback journal in one process. Throttling retries, continuation of pending keys (`ATOMIC=false`) and the time reserve cover the 15-minute Lambda limit for typical sizes. Split very large promotions into several releases. |
| Git publishing is not queued through Amazon SQS | The export raises `GitPublishError` after the S3 write, so Lambda's asynchronous retries, the DLQ and the `GitPublishFailures` alarm handle a failed publish, and the daily reconciliation bulk export repairs drift. |
| `mapping_resolver.py` is not split up | Splitting it is a large refactor with no change in behaviour. Direct tests cover the stub builder, the dependency graph, the Connect client, overrides and the safety behaviour instead. |
| Templates are compared by SHA-256 of the Git document | The order gate (`promote_after`) needs a value that is identical for identical templates in every environment; `connect_template.document_sha256` hashes the canonical JSON. |
| The buildspec embeds `promote.py` and `connect_template.py` | The repository holds the templates people promote, so its content must never change the promotion logic. The embedded buildspec is checked against a 20,000-character limit at plan time. |
| An alias created by a failed release is kept | Nothing can reference an alias that did not exist before the release, and keeping it means the importer needs no Connect delete permission. |

Known limits are listed in the [README](../README.md#constraints-and-limitations).
