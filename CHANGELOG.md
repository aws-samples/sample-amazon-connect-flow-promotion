# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

Promotion hardening. Upgrading a deployment of the initial release? Read
[Migration](infra/README.md#migration) first.

### Added

- Pipeline **Plan** stage: every execution delivers the selection under `plans/<execution id>/` and
  runs the importer read-only before the approval; the approval shows the plan summary and links to
  the Plan build. See [Promotion pipeline](infra/README.md#promotion-pipeline).
- Pipeline variables `RELEASE` (release manifests `releases/<name>.json` in the export repository)
  and `ATOMIC` (roll back the whole run on failure, default `true`), and the
  `release_command_examples` output for promotions pinned to a commit
  ([promotion guide](docs/promotion-guide.md#2b-promoting-through-a-pipeline-recommended-for-separate-environments)).
- Promotions table `<prefix>-promotions` (DynamoDB, point-in-time recovery, deletion protection)
  and the per-environment order gate `promote_after`, which accepts only templates identical
  (SHA-256) to what another environment received ([Governance](docs/promotion-guide.md#governance)).
- `require_distinct_approver` per environment, and one approver managed policy per environment
  (output `approver_policy_arns`).
- `allow_unpublished` per pipeline environment and `import_unpublished` in the destination stack:
  templates exported from never-published resources (`status: SAVED`) are refused unless both are set.
- Importer **plan mode** (`"mode": "plan"`), **preflight** (`preflight`), **rollback**
  (`rollback_on_failure`), **unchanged detection**, **version before update**
  (`create_version_before_update`) and **release aliases** (`release_alias_name`) for one-step
  cutover and rollback ([Import](docs/promotion-guide.md#2-import-destination-side)).
- Importer request field `keys` (exact objects), and response fields `unchanged`, `rolled_back`,
  `mode`, `plan`, `preflight`, `rollback`, `rollback_results`, `release`, `pending`,
  `time_budget_exhausted`, `archived_superseded` and `listing_truncated`
  ([Response](docs/promotion-guide.md#response)).
- Template schema v2: `schema_version`, `status` (`PUBLISHED` or `SAVED`) and a decoded `references`
  block in the S3 template and the Git document; `changed_by`, `source_event_time` and
  `source_event_id` in the S3 template; `Changed-by` and `Event-id` trailers on single-export commits
  ([template format](docs/promotion-guide.md#what-a-template-looks-like)).
- Exporter `bulk_export` direct invoke, deadline-aware bulk exports that continue in a new invocation
  (`bulk_export_continuation`), and the reconciliation schedule `reconcile_schedule_expression`
  (default `rate(1 day)`, output `reconcile_rule_name`) ([Bulk export](docs/promotion-guide.md#bulk-export)).
- Exporter superseded-export archiving (`archive_superseded_exports`) and required Git publishing
  (`git_publish_required`).
- EMF metrics in namespace `ConnectFlowPromotion` (`metrics_namespace`) and CloudWatch alarms on
  Lambda errors, DLQ messages and failure metrics, sent to a per-stack alarm topic with its own KMS
  key (`enable_alarms`, `alarm_emails`, `alarm_topic_arn`, output `alarm_topic_arn`;
  module `infra/modules/alarm_topic`). See [Alarms](infra/README.md#alarms).
- Destination variables `allowed_override_accounts`, `plan_retention_days`, `pipeline_role_name`,
  `mapping_table_name`, `import_notification_topic_name`, `metrics_namespace`; output
  `promotion_trusted_role_arns`. Pipeline variable `deletion_protection`; outputs
  `promotions_table` and `approver_policy_arns`.
- Shared module `lambdas/shared` (`connect_template.py`, `emf_metrics.py`) with its own tests,
  packaged into both Lambdas and embedded in the pipeline's buildspec.
- GitHub Actions workflow [`.github/workflows/ci.yml`](.github/workflows/ci.yml): Python 3.12 tests,
  Lambda package checks, Terraform fmt / validate / test per stack, Bandit, Checkov and pip-audit.
- Cross-component contract test: the exporter's golden Git document
  (`lambdas/contact-flow-exporter/src/tests/fixtures/contract/`) is promoted with the real
  `promote.py` into the importer handler (`lambdas/contact-flow-importer/src/tests/test_contract.py`).
- Direct tests for the importer's stub builder, dependency graph, Connect client, overrides and
  run safety, and for the exporter's metrics.
- [CHANGELOG.md](CHANGELOG.md), a [Migration](infra/README.md#migration) guide and
  [design notes](docs/architecture.md#design-notes).

### Changed
- AWS provider `>= 6.0.0, < 7.0.0` (was 5.x); each stack commits its `.terraform.lock.hcl`
  ([Migration](infra/README.md#migration)).
- A resource the importer creates in a run (a stub in pass 1, filled in a later pass) reports
  `created`, matching the plan's `create` action (was `updated`).

- The exporter always exports the Describe state of the bare resource ID (published content once
  published), never the CloudTrail request content.
- Import notification topic and DynamoDB mapping table names include `target_env`:
  `<prefix>-<target_env>-import-notifications` and `<prefix>-<target_env>-flow-mappings`.
- Importer `ARCHIVE_AFTER_IMPORT` defaults to `false`; the destination variable
  `archive_after_import` defaults to `null`, which follows `create_import_bucket`.
- Archiving also moves every older version of an imported resource to `<archive_root>/superseded/`;
  imported objects go to `<archive_root>/imported/`.
- Pipeline variable `RESOURCES` defaults to `none`; exactly one of `RESOURCES` and `RELEASE` is
  required. Boolean variables accept only `true` or `false`.
- The importer's `imported` count excludes resources whose content was already up to date (now
  `unchanged`). HTTP 207 also covers rolled-back runs and failed releases.
- `promote.py` retries an importer that is busy (`TooManyRequestsException`) for about 10 minutes
  and, with `ATOMIC=false`, continues pending resources for up to 5 more invocations. The CodeBuild
  timeout is 120 minutes.
- The exporter's IAM policy adds list, read, delete and `<archive_root>/superseded/` write
  permissions (superseded archiving) and `lambda:InvokeFunction` on itself (continuation), each only
  when its feature is on.

### Fixed

- Repeated imports no longer walk backwards through history: archiving moved only the imported key,
  so the next run picked an older save of the same resource.
- Listings no longer stop after 1,000 objects; they page through the whole prefix (cap
  `LIST_MAX_OBJECTS`, default 100,000, reported as `listing_truncated`).
- Name lookups use the exporter's file-name rules on both sides, so names with brackets, spaces or
  other replaced characters are found.
- An S3 event for an older save is skipped when a newer save of the same resource exists.
- A failed CodeCommit or Bitbucket publish is no longer silent: with `GIT_PUBLISH_REQUIRED=true` the
  invocation fails after the S3 write, so retries, the DLQ and an alarm catch it.
- Late or reordered change events no longer overwrite a newer export with older content.

### Security

- The promotion role trusts exactly one CodeBuild role ARN per pipeline account
  (`<prefix>-<env>-promote-codebuild`, or `pipeline_role_name`) instead of a role-name pattern, and
  allows `sts:SetSourceIdentity`; `promote.py` sets `SourceIdentity` to `pipeline-<execution id>` or
  `manual-<caller>` ([SECURITY.md](SECURITY.md#security-design-of-the-sample)).
- `destination_environments` grants each environment's exact importer role read-only access to the
  exports and its own mapping document, and denies every listed role writes and deletes under the
  export prefix and archive root (`DenyImporterWrites`).
- The importer validates every request: `bucket` must equal `S3_BUCKET`, keys and prefixes must stay
  under `connect-exports/` or `plans/`, `source_env` and `change_id` are checked, and at most 500
  names or keys are accepted. S3 events for other buckets and for `plans/` are ignored.
- Override ARNs must match the target's partition, Region, account (or `allowed_override_accounts`)
  and Connect instance. The importer's own flow-ID records live under `contact_flow_id`, apart from
  operator overrides, and are checked against live target flows.
- The importer's archive, version and alias permissions are granted only when those features are on;
  it has no Connect delete action.
- The pipeline's buildspec embeds `promote.py` and `connect_template.py`, so repository content
  cannot change the promotion logic.
- Documented known limit: a principal with `codebuild:StartBuild` on a promote project can skip the
  approval; deny it to people ([Known security considerations](SECURITY.md#known-security-considerations)).

### Deprecated

- `destination_account_ids` in the source stack. It now grants read-only access to any role named
  `<prefix>-*-flow-importer-role` of the listed accounts, without a mapping document, and the plan
  warns while it is set. Use `destination_environments` ([Migration](infra/README.md#migration)).
