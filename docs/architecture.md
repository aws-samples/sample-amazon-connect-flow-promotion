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
([SVG](images/architecture-core-flow.svg), [PNG](images/architecture-core-flow.png)). The Mermaid
diagrams below are the same design in editable text form; GitHub renders them.

## Components

| Stack | Folder | Owns |
|---|---|---|
| Source | `infra/source` | Source Connect instance, optional CodeCommit repo (the Exporter commits to it directly, like the Bitbucket publisher), CloudTrail trail (optional), EventBridge rule, Exporter Lambda (+ DLQ, logs), **export S3 bucket**, optional Bitbucket secret |
| Destination | `infra/destination` | Target Connect instance, Importer Lambda (+ DLQ, logs), SNS topic, mapping store (SSM / DynamoDB / Connect data table / S3), schedule and S3 import triggers |
| Pipeline | `infra/pipeline` | One CodePipeline + CodeBuild per environment (approval gate, explicit selection, assumes that environment's promotion role) |
| Shared | `infra/modules` | `connect_instance` and `lambda_function` building blocks |

The stacks share no state. The only link is the export bucket name (plus a bucket policy
when the destination is in another account).

## Flow

```mermaid
flowchart LR
  subgraph SRC["SOURCE stack (account A, region A)"]
    SC["Amazon Connect<br/>SOURCE instance"] -->|API call| CT["CloudTrail"]
    CT --> EB["EventBridge rule<br/>source instance only,<br/>ignores errorCode"]
    EB --> EX["Exporter Lambda"]
    EX -->|"Describe* (read-only)"| SC
    EX -.->|optional| GIT["Bitbucket via<br/>Secrets Manager"]
    EX --> DLQ1[("SQS DLQ")]
    EX -->|PutObject| S3[("S3 export bucket<br/>connect-exports/ - archive/")]
  end

  subgraph DST["DESTINATION stack (account B, region B)"]
    TRG["Triggers:<br/>invoke flow_names (single)<br/>invoke batch_import (bulk)<br/>EventBridge schedule<br/>S3 event (same acct+region)"] --> IM["Importer Lambda<br/>order - stub - resolve - upsert - archive"]
    IM --> TC["Amazon Connect<br/>TARGET instance"]
    IM --> SNS["SNS summary"]
    IM <--> MAP[("Mapping store<br/>SSM / DynamoDB / S3 / data table")]
    IM --> DLQ2[("SQS DLQ")]
  end

  S3 <-->|"Get / List / Archive<br/>(bucket policy if cross-account)"| IM
```

## Importer pipeline

```mermaid
flowchart LR
  A["1 Read<br/>newest export per name"] --> B["2 Order<br/>modules, views before flows"]
  B --> C["3 Stub<br/>create missing targets"]
  C --> D["4 Resolve<br/>live lookup, override, typed dummy"]
  D --> E["5 Upsert<br/>create/update, up to 5 passes"]
  E --> F["6 Finish<br/>archive successes, SNS summary,<br/>failures stay for retry"]
```

See [promotion-guide.md](promotion-guide.md) for the triggers and payloads of every path.
