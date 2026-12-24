#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Promote selected Connect flows / modules / views from a repository checkout
into ONE target environment.

Run by the pipeline's Plan and Promote actions (and by hand from a checkout of
the export repository). It never talks to the source environment: it reads the
templates in the working directory, assumes the target's promotion role,
delivers the selection to the target's import bucket and invokes the target's
importer once with the exact object keys, so modules/views and the flows that
use them are resolved in one dependency graph.

Responsibilities
  - selection: RESOURCES (names | ALL) or RELEASE (releases/<RELEASE>.json:
    {"resources": [...], "change_id"?, "include_dependencies"?, "description"?}),
    optionally plus the modules/views/flows the selection references
  - local checks: schema version, one template per resource, SAVED templates
    refused unless ALLOW_UNPUBLISHED
  - order gate (PROMOTE_AFTER): every template must already be in that environment,
    identical (connect_template.document_sha256), per the promotions table
  - plan: deliver under <PLAN_PREFIX>/<plan id>/, importer mode=plan, readable plan,
    PLAN_SUMMARY for the approval; fails when anything is unresolved
  - apply: distinct-approver check, delivery, importer mode=apply (throttling retries,
    pending keys continued when ATOMIC=false), promotions table record
  - audit: the AssumeRole SourceIdentity names the pipeline execution (or the caller)

Environment variables
  PROMOTE_MODE           plan | apply (default apply)
  RESOURCES / RELEASE    exactly one; the other none (empty selection = failure)
  CHANGE_ID              change reference (default: the release's change_id)
  DRY_RUN                "true" = list the selection; no AWS call, nothing delivered
  INCLUDE_DEPENDENCIES   "true" = add referenced modules/views/flows (a release's setting wins)
  ATOMIC                 "true" (default) = the importer rolls the run back on any failure;
                         "false" = keep what succeeded, continue pending resources
  SOURCE_ENV, TARGET_ENV, TARGET_REGION, PROMOTION_ROLE_ARN, IMPORT_BUCKET,
  EXPORT_PREFIX (connect-exports), PLAN_PREFIX (plans), IMPORTER_FUNCTION
                         the target environment (set on the CodeBuild project)
  PROMOTIONS_TABLE, PROMOTE_AFTER, ALLOW_UNPUBLISHED, REQUIRE_APPROVAL,
  REQUIRE_DISTINCT_APPROVER, PIPELINE_NAME
                         governance (set on the CodeBuild project)
  PIPELINE_EXECUTION_ID, COMMIT_ID   set by the pipeline actions
  PLAN_VARIABLES_DIR     where the plan writes PLAN_SUMMARY for the buildspec to export
"""

import glob
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    import connect_template
except ImportError:  # run by hand from a checkout of this sample: use the shared copy
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "lambdas", "shared"))
    import connect_template  # noqa: E402

TYPE_FOLDER = connect_template.FOLDERS
FOLDERS = tuple(TYPE_FOLDER.values())  # dependency-friendly order
RELEASE_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
RELEASE_FIELDS = ("resources", "change_id", "include_dependencies", "description")
UNSET = ("", "none", "n/a", "-")
SESSION_UNSAFE = re.compile(r"[^\w+=,.@-]", re.ASCII)
EXECUTION_ID = re.compile(r"[A-Za-z0-9-]{1,64}")

REQUIRED_FOR_DELIVERY = ("TARGET_REGION", "PROMOTION_ROLE_ARN", "IMPORT_BUCKET", "IMPORTER_FUNCTION")
FAILED_STATUSES = ("failed", "skipped", "rolled_back")
APPROVE_STAGE = APPROVE_ACTION = "Approve"  # names of the pipeline's approval stage and action

THROTTLE_BUDGET_SECONDS = 600  # the importer runs with reserved concurrency 1: wait for a running import
THROTTLE_FIRST_DELAY, THROTTLE_MAX_DELAY = 5, 60
MAX_CONTINUATION_ROUNDS = 5
# Role chaining caps the promotion role session at one hour; a client is only created with more
# than this left, so one importer run (read timeout 16 minutes) always fits in its session.
CREDENTIAL_MARGIN = timedelta(minutes=30)
SUMMARY_LIMIT = 300  # keeps the approval comment (fixed text + PLAN_SUMMARY) readable in the console and e-mail

sleep = time.sleep


def env(name, default=""):
    return os.environ.get(name, default).strip()


def fail(message):
    sys.exit(f"ERROR: {message}")


def unset(value):
    return value.strip().lower() in UNSET


def flag(name, default=False):
    """Strict boolean variable: a typo must never turn a dry run into a real promotion."""
    value = env(name).lower()
    if not value:
        return default
    if value not in ("true", "false"):
        fail(f"{name} must be true or false, not {value!r}.")
    return value == "true"


def aws_client(service, **kwargs):
    """boto3 client (imported late so dry runs work without the AWS SDK)."""
    import boto3

    return boto3.client(service, **kwargs)


def check_delivery_settings():
    """Fail with an actionable message before any AWS call when a setting is missing."""
    required = REQUIRED_FOR_DELIVERY + (("TARGET_ENV",) if env("PROMOTIONS_TABLE") else ())
    missing = [name for name in required if not env(name)]
    if missing:
        fail(f"missing environment variable(s): {', '.join(missing)}. "
             "The pipeline stack sets them on the CodeBuild project; set them yourself when running by hand.")


def decode(token):
    """Placeholder key -> resource name (the key itself when it is not valid)."""
    return connect_template.decode_key(token) or token


# --------------------------------------------------------------------------
# Repository, selection and local checks
# --------------------------------------------------------------------------
def load_repo():
    """{(resource_type, name): (path, document)} for every template in the checkout."""
    index = {}
    for rtype, folder in TYPE_FOLDER.items():
        for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
            try:
                with open(path, encoding="utf-8") as handle:
                    document = json.load(handle)
            except ValueError as exc:
                fail(f"{path} is not valid JSON: {exc}")
            if not isinstance(document, dict) or document.get("resource_type") != rtype or not document.get("resource_name"):
                fail(f"{path} is not a {rtype} template (resource_type / resource_name missing or wrong).")
            try:
                connect_template.schema_version_of(document)
            except connect_template.UnsupportedSchemaVersion as exc:
                fail(f"{path}: {exc}")
            key = (rtype, document["resource_name"])
            if key in index:
                fail(f"{index[key][0]} and {path} both hold {rtype} {key[1]!r}; keep one.")
            index[key] = (path, document)
    return index


def dependencies(document):
    """Resources of the three promotable types a template references."""
    found = connect_template.find_placeholders(document.get("content"), connect_template.PROMOTABLE_TYPES)
    return {(token, name if name is not None else placeholder) for placeholder, token, name in found}


def read_release(name):
    """Validated release manifest releases/<name>.json from the checkout."""
    if not RELEASE_NAME.fullmatch(name):
        fail(f"RELEASE {name!r} is not a valid release name (1-100 letters, digits, '.', '_' or '-').")
    path = os.path.join("releases", f"{name}.json")
    if not os.path.isfile(path):
        fail(f"release manifest {path} is not in this commit.")
    try:
        with open(path, encoding="utf-8") as handle:
            manifest = json.load(handle)
    except ValueError as exc:
        fail(f"{path} is not valid JSON: {exc}")
    if not isinstance(manifest, dict):
        fail(f"{path} must be a JSON object.")
    unknown = sorted(set(manifest) - set(RELEASE_FIELDS))
    if unknown:
        fail(f"{path}: unknown field(s) {unknown}; allowed: {list(RELEASE_FIELDS)}.")
    resources = manifest.get("resources")
    if not isinstance(resources, list) or not resources or not all(isinstance(r, str) and r.strip() for r in resources):
        fail(f"{path}: 'resources' must be a non-empty list of resource names.")
    if not isinstance(manifest.get("include_dependencies", False), bool):
        fail(f"{path}: 'include_dependencies' must be true or false.")
    for field in ("change_id", "description"):
        if not isinstance(manifest.get(field, ""), str):
            fail(f"{path}: '{field}' must be a string.")
    return manifest


def resolve_selection():
    """(wanted names, change id, include dependencies, label) from RESOURCES / RELEASE / CHANGE_ID."""
    resources, release = env("RESOURCES"), env("RELEASE")
    if unset(resources) and unset(release):
        fail("RESOURCES is empty and RELEASE is none. List the flows/modules/views to promote in RESOURCES "
             "(comma separated) or ALL, or name a release manifest (releases/<RELEASE>.json) in RELEASE.")
    if not unset(resources) and not unset(release):
        fail("RESOURCES and RELEASE are both set; give exactly one and set the other to none.")
    change = "" if unset(env("CHANGE_ID")) else env("CHANGE_ID")
    include = flag("INCLUDE_DEPENDENCIES")
    if unset(release):
        wanted, label = [n.strip() for n in resources.split(",") if n.strip()], "selection"
        if not wanted:
            fail("RESOURCES is empty. List the flows/modules/views to promote (comma separated) or ALL.")
    else:
        manifest = read_release(release)
        wanted, label = [n.strip() for n in manifest["resources"]], f"release {release}"
        if "include_dependencies" in manifest:
            if manifest["include_dependencies"] != include:
                print(f"NOTE: the release manifest sets include_dependencies={str(manifest['include_dependencies']).lower()}; "
                      "INCLUDE_DEPENDENCIES is ignored.")
            include = manifest["include_dependencies"]
        change = change or manifest.get("change_id", "").strip()
    if wanted != ["ALL"] and "ALL" in wanted:
        fail("ALL cannot be combined with other names.")
    return wanted, change, include, label


def select(index, wanted, include_deps):
    by_name = {}
    for (rtype, name), item in index.items():
        by_name.setdefault(name, []).append((rtype, name))
    if wanted == ["ALL"]:
        chosen = set(index)
    else:
        chosen, missing = set(), []
        for name in wanted:
            if name in by_name:
                chosen.update(by_name[name])
            else:
                missing.append(name)
        if missing:
            similar = {connect_template.name_match_key(n): n for n in by_name}
            hints = [f"{m!r} -> {similar[connect_template.name_match_key(m)]!r}" for m in missing
                     if connect_template.name_match_key(m) in similar]
            fail(f"not found in the repository: {missing}. Names are matched exactly as shown in Connect."
                 + (f" Did you mean: {', '.join(hints)}?" if hints else ""))
    notes = []
    queue = list(chosen)
    while queue:
        current = queue.pop()
        for dep in dependencies(index[current][1]):
            if dep in chosen or dep == current:
                continue
            if dep not in index:
                notes.append(f"{current[1]!r} references {dep[0]} {dep[1]!r}, which is not in the repository")
            elif include_deps:
                chosen.add(dep)
                queue.append(dep)
                notes.append(f"{current[1]!r} needs {dep[0]} {dep[1]!r}: added to the promotion")
            else:
                notes.append(
                    f"{current[1]!r} references {dep[0]} {dep[1]!r}, which you did not select "
                    "(it must already exist in the target, or set INCLUDE_DEPENDENCIES=true)"
                )
    return sorted(chosen, key=lambda k: (FOLDERS.index(TYPE_FOLDER[k[0]]), k[1] or "")), notes


def refuse_unpublished(index, chosen):
    """Fail on SAVED (never published) templates unless this environment allows them."""
    drafts = [f"{rtype} {name!r}" for rtype, name in chosen if connect_template.is_unpublished(index[(rtype, name)][1])]
    if drafts and not flag("ALLOW_UNPUBLISHED"):
        fail(f"unpublished template(s) (status SAVED) selected: {', '.join(drafts)}. Publish them in the source "
             "environment so the exporter writes the published content, or set allow_unpublished for this "
             "environment in the pipeline stack.")
    for draft in drafts:
        print(f"  NOTE: {draft} is unpublished (status SAVED); allowed for this environment")


def resource_id(rtype, name):
    return f"{rtype}#{name}"


def references_of(document):
    """'queue Sales, prompt Welcome, ...' from a template's references block (decoded placeholders)."""
    refs = document.get("references")
    if isinstance(refs, dict) and refs:
        pairs = sorted({(str(r.get("type")), str(r.get("name"))) for r in refs.values() if isinstance(r, dict)})
    else:
        pairs = sorted(dependencies(document))
    text = ", ".join(f"{kind} {name}" for kind, name in pairs[:15])
    return text + (f", ... {len(pairs) - 15} more" if len(pairs) > 15 else "")


# --------------------------------------------------------------------------
# Governance: order gate, approver, promotions table
# --------------------------------------------------------------------------
def check_order_gate(index, chosen):
    """With PROMOTE_AFTER: every selected template must be what was last promoted to that environment."""
    after = env("PROMOTE_AFTER")
    if unset(after):
        return
    table = env("PROMOTIONS_TABLE")
    if not table:
        fail("PROMOTE_AFTER is set but PROMOTIONS_TABLE is not; the order gate cannot be checked.")
    ddb = aws_client("dynamodb")
    problems = []
    for rtype, name in chosen:
        item = ddb.get_item(
            TableName=table,
            Key={"environment": {"S": after}, "resource": {"S": resource_id(rtype, name)}},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            problems.append(f"{rtype} {name!r} was never promoted to {after}")
        elif item.get("sha256", {}).get("S") != connect_template.document_sha256(index[(rtype, name)][1]):
            problems.append(f"{rtype} {name!r} differs from what {after} got (commit "
                            f"{item.get('commit_id', {}).get('S', '?')}, {item.get('promoted_at', {}).get('S', '?')})")
    if problems:
        fail(f"order gate: promote to {after} first, then promote the same commit here.\n  - " + "\n  - ".join(problems))
    print(f"Order gate passed: all {len(chosen)} template(s) match what was promoted to {after}.")


def find_approver(cp, pipeline, execution_id):
    """ARN of who approved this execution's Approve action (the latest successful one), or None."""
    approvals = []
    request = {"pipelineName": pipeline, "filter": {"pipelineExecutionId": execution_id}}
    while True:
        page = cp.list_action_executions(**request)
        approvals += [d for d in page.get("actionExecutionDetails", []) if d.get("stageName") == APPROVE_STAGE
                      and d.get("actionName") == APPROVE_ACTION and d.get("status") == "Succeeded"]
        if not page.get("nextToken"):
            break
        request["nextToken"] = page["nextToken"]
    if not approvals:
        return None
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return max(approvals, key=lambda d: d.get("lastUpdateTime") or oldest).get("updatedBy")


def check_approval():
    """Approver to record; with REQUIRE_DISTINCT_APPROVER fails unless someone else than the starter approved."""
    distinct = flag("REQUIRE_DISTINCT_APPROVER")
    if not (distinct or flag("REQUIRE_APPROVAL")):
        return None
    pipeline, execution_id = env("PIPELINE_NAME"), env("PIPELINE_EXECUTION_ID")
    if not (pipeline and execution_id):
        if distinct:
            fail("REQUIRE_DISTINCT_APPROVER needs PIPELINE_NAME and PIPELINE_EXECUTION_ID: promote through the pipeline.")
        return None
    cp = aws_client("codepipeline")
    if not distinct:
        try:
            return find_approver(cp, pipeline, execution_id)
        except Exception as exc:  # noqa: BLE001 - naming the approver in the record is best-effort here
            print(f"WARNING: could not read the approver ({exc}); the promotion record will not name one.")
            return None
    execution = cp.get_pipeline_execution(pipelineName=pipeline, pipelineExecutionId=execution_id)["pipelineExecution"]
    if execution.get("status") != "InProgress":
        fail(f"pipeline execution {execution_id} is {execution.get('status')}, not InProgress; "
             "the approval of a finished execution cannot be reused.")
    starter = (execution.get("trigger") or {}).get("triggerDetail")
    approver = find_approver(cp, pipeline, execution_id)
    if not approver or not starter:
        fail(f"cannot verify the approval of execution {execution_id} (approver: {approver or '?'}, "
             f"started by: {starter or '?'}); require_distinct_approver needs both.")
    if approver.strip().lower() == starter.strip().lower():
        fail(f"{approver} started this execution and approved it; require_distinct_approver needs someone else "
             "to approve. Start a new execution and let another person approve it.")
    print(f"Approved by {approver} (started by {starter}).")
    return approver


def record_promotions(index, chosen, change, approver):
    """One item per promoted template: what the next environment's order gate compares against."""
    table = env("PROMOTIONS_TABLE")
    if not table:
        print("NOTE: PROMOTIONS_TABLE is not set; this promotion is not recorded for later order gates.")
        return
    ddb = aws_client("dynamodb")
    common = {
        "commit_id": env("COMMIT_ID") or env("CODEBUILD_RESOLVED_SOURCE_VERSION"),
        "change_id": change,
        "execution_id": env("PIPELINE_EXECUTION_ID"),
        "approved_by": approver,
        "promoted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        for rtype, name in chosen:
            item = {
                "environment": env("TARGET_ENV"),
                "resource": resource_id(rtype, name),
                "sha256": connect_template.document_sha256(index[(rtype, name)][1]),
                **common,
            }
            ddb.put_item(TableName=table, Item={k: {"S": v} for k, v in item.items() if v})
    except Exception as exc:  # noqa: BLE001 - the import succeeded; say exactly what is missing
        fail(f"the templates were promoted, but recording them in {table} failed ({exc}). Re-run the Promote "
             "action: unchanged templates are not modified again and the record is written.")
    print(f"Recorded {len(chosen)} template(s) as promoted to {env('TARGET_ENV')} in {table}.")


# --------------------------------------------------------------------------
# Target environment: credentials, delivery, importer
# --------------------------------------------------------------------------
def session_name(change):
    return ("promote-" + (SESSION_UNSAFE.sub("-", change) or "manual"))[:64]


def source_identity(sts):
    """'pipeline-<execution id>' or 'manual-<caller session>': kept on every call the session makes."""
    execution_id = env("PIPELINE_EXECUTION_ID")
    if execution_id:
        raw = f"pipeline-{execution_id}"
    else:
        raw = f"manual-{sts.get_caller_identity().get('Arn', '').rsplit('/', 1)[-1] or 'unknown'}"
    return SESSION_UNSAFE.sub("-", raw)[:64]


class Target:
    """Clients in the target account through its promotion role, re-assumed before the credentials run out."""

    def __init__(self, change):
        self.change = change
        self.credentials = None
        self.identity = None

    def client(self, service, **kwargs):
        if self.credentials is None or self.credentials["Expiration"] - datetime.now(timezone.utc) < CREDENTIAL_MARGIN:
            sts = aws_client("sts")
            self.identity = self.identity or source_identity(sts)
            self.credentials = sts.assume_role(
                RoleArn=env("PROMOTION_ROLE_ARN"),
                RoleSessionName=session_name(self.change),
                SourceIdentity=self.identity,
            )["Credentials"]
            print(f"assumed {env('PROMOTION_ROLE_ARN')} (source identity {self.identity})")
        return aws_client(
            service,
            aws_access_key_id=self.credentials["AccessKeyId"],
            aws_secret_access_key=self.credentials["SecretAccessKey"],
            aws_session_token=self.credentials["SessionToken"],
            region_name=env("TARGET_REGION"),
            **kwargs,
        )


def deliver(target, index, chosen, key_prefix, source_env):
    """Upload the selected templates under key_prefix; {(type, name): key}."""
    s3, keys = target.client("s3"), {}
    for rtype, name in chosen:
        path, document = index[(rtype, name)]
        key = f"{key_prefix}/{TYPE_FOLDER[rtype]}/{source_env}/{os.path.basename(path)}"
        s3.put_object(
            Bucket=env("IMPORT_BUCKET"),
            Key=key,
            Body=(json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            ServerSideEncryption="AES256",
            ContentType="application/json",
        )
        keys[(rtype, name)] = key
        print(f"delivered s3://{env('IMPORT_BUCKET')}/{key}")
    return keys


def invoke_importer(target, payload):
    """(statusCode, body) of one synchronous importer run; throttling is retried for about ten minutes.

    SDK retries stay off: a retried call after a timeout could import twice. TooManyRequestsException
    is safe to retry - Lambda rejected the call before running the function.
    """
    from botocore.config import Config
    from botocore.exceptions import ClientError

    waited, delay = 0, THROTTLE_FIRST_DELAY
    while True:
        lam = target.client("lambda", config=Config(read_timeout=960, retries={"max_attempts": 0}))
        try:
            response = lam.invoke(FunctionName=env("IMPORTER_FUNCTION"), Payload=json.dumps(payload).encode())
            break
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TooManyRequestsException":
                raise
            if waited >= THROTTLE_BUDGET_SECONDS:
                fail(f"the importer stayed busy (TooManyRequestsException) for {waited} s; nothing was imported by "
                     "this call. Re-run the action when the running import has finished.")
            pause = min(delay, THROTTLE_MAX_DELAY, THROTTLE_BUDGET_SECONDS - waited)
            print(f"importer busy (TooManyRequestsException); retrying in {pause} s")
            sleep(pause)
            waited, delay = waited + pause, delay * 2
    result = json.loads(response["Payload"].read() or b"{}")
    if response.get("FunctionError"):
        fail(f"the importer failed: {result.get('errorType')}: {result.get('errorMessage')}")
    body = result.get("body", result)
    if isinstance(body, str):
        body = json.loads(body)
    status = result.get("statusCode") or 200
    if status >= 400:
        fail(f"the importer rejected the request (HTTP {status}): {body.get('error') or body.get('message') or body}")
    return status, body


def importer_payload(keys, change, source_env, mode, **extra):
    return {"source_env": source_env, "bucket": env("IMPORT_BUCKET"), "keys": keys, "change_id": change or None,
            "mode": mode, **extra}


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------
def print_plan(rows, index):
    for row in rows:
        rtype, name = row.get("resource_type"), row.get("resource_name")
        action = "UNRESOLVED" if row.get("unresolved") else (row.get("action") or row.get("status") or "-")
        changes = row.get("changes") or {}
        detail = (f"  (blocks +{changes.get('actions_added', 0)} -{changes.get('actions_removed', 0)} "
                  f"~{changes.get('actions_changed', 0)})") if changes else ""
        print(f"  {action:<10} {rtype or '-':<20} {name}{detail}")
        for ref in row.get("unresolved") or []:
            print(f"      unresolved {ref.get('token')} {ref.get('key')!r}: {ref.get('reason')}")
        for warning in row.get("warnings") or []:
            print(f"      warning: {warning}")
        if row.get("status") in ("failed", "skipped") and not row.get("unresolved"):
            print(f"      {row.get('status')}: {row.get('error') or row.get('reason') or ''}")
        if action in ("create", "update") and (rtype, name) in index:
            refs = references_of(index[(rtype, name)][1])
            if refs:
                print(f"      references: {refs}")


def plan_counts(body, rows):
    counts = {"create": 0, "update": 0, "unchanged": 0, "unresolved": 0}
    for row in rows:
        if row.get("unresolved"):
            counts["unresolved"] += 1
        elif row.get("action") in counts:
            counts[row["action"]] += 1
    reported = body.get("plan")
    if isinstance(reported, dict):
        counts.update({k: int(reported[k]) for k in counts if isinstance(reported.get(k), int)})
    return counts


def plan_summary(label, change, counts, rows):
    """One line of at most SUMMARY_LIMIT characters for the approval."""
    head = (f"{label}{f' ({change})' if change else ''} -> {env('TARGET_ENV') or '-'}: {counts['create']} create, "
            f"{counts['update']} update, {counts['unchanged']} unchanged, {counts['unresolved']} unresolved")
    groups = []
    for action in ("create", "update", "unresolved"):
        names = [str(r.get("resource_name")) for r in rows
                 if ("unresolved" if r.get("unresolved") else r.get("action")) == action]
        if names:
            groups.append(f"{action}: {', '.join(names)}")
    text = " ".join((head + (" | " + "; ".join(groups) if groups else "")).split())
    return text if len(text) <= SUMMARY_LIMIT else text[: SUMMARY_LIMIT - 3] + "..."


def write_plan_variables(summary):
    """PLAN_SUMMARY file the buildspec exports to the approval (only inside CodeBuild)."""
    print(f"Plan summary: {summary}")
    directory = env("PLAN_VARIABLES_DIR")
    if directory:
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "PLAN_SUMMARY"), "w", encoding="utf-8") as handle:
            handle.write(summary)


def run_plan(target, index, chosen, change, label, source_env, prefix):
    plan_id = env("PIPELINE_EXECUTION_ID") or uuid.uuid4().hex
    if not EXECUTION_ID.fullmatch(plan_id):
        fail(f"PIPELINE_EXECUTION_ID {plan_id!r} is not a pipeline execution ID.")
    plan_prefix = (env("PLAN_PREFIX") or "plans").strip("/")
    keys = deliver(target, index, chosen, f"{plan_prefix}/{plan_id}/{prefix}", source_env)
    _, body = invoke_importer(target, importer_payload([keys[k] for k in chosen], change, source_env, "plan"))
    rows = body.get("results") or []
    print(f"Plan {plan_id} for {env('TARGET_ENV')} (nothing was changed in the target):")
    print_plan(rows, index)
    counts = plan_counts(body, rows)
    write_plan_variables(plan_summary(label, change, counts, rows))
    planned = {(r.get("resource_type"), r.get("resource_name")) for r in rows}
    problems = [f"{r.get('resource_type')} {r.get('resource_name')!r}: {r.get('status')}" for r in rows
                if r.get("unresolved") or r.get("status") in FAILED_STATUSES]
    problems += [f"{rtype} {name!r}: not in the plan" for rtype, name in chosen if (rtype, name) not in planned]
    if problems:
        fail("the plan is not clean, so nothing will be promoted:\n  - " + "\n  - ".join(problems)
             + "\nCreate the missing resources in the target, add a mapping override, or promote the referenced "
               "modules/views/flows too (INCLUDE_DEPENDENCIES=true).")
    print("Plan is clean.")


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------
def print_results(rows):
    for item in rows:
        detail = item.get("error") or item.get("reason") or item.get("note") or ""
        print(f"  {item.get('resource_type', '-'):<20} {item.get('resource_name')}: {item.get('status')} {detail}")


def run_apply(target, index, chosen, change, source_env, prefix, atomic):
    keys = deliver(target, index, chosen, prefix, source_env)
    payload = importer_payload([keys[k] for k in chosen], change, source_env, "apply", rollback_on_failure=atomic)
    rows, releases, rounds = {}, [], 0
    while True:
        status, body = invoke_importer(target, payload)
        for row in body.get("results") or []:
            rows[(row.get("resource_type"), row.get("resource_name"))] = row
        releases += body.get("release") or []
        pending = body.get("pending") or []
        print(f"importer: HTTP {status}  imported={body.get('imported')} unchanged={body.get('unchanged')} "
              f"failed={body.get('failed')} skipped={body.get('skipped')} rolled_back={body.get('rolled_back')} "
              f"pending={len(pending)}")
        if body.get("rollback"):
            print("  the importer rolled back this run's changes (ATOMIC=true)")
        pending_keys = [p.get("key") or keys.get((p.get("resource_type"), p.get("resource_name"))) for p in pending]
        pending_keys = [k for k in pending_keys if k]
        # Like the importer within one run, a continuation keeps going after a failed resource.
        if not pending_keys or atomic or rounds >= MAX_CONTINUATION_ROUNDS:
            break
        rounds += 1
        print(f"importer time budget ran out; continuing {len(pending_keys)} pending resource(s) "
              f"(round {rounds} of {MAX_CONTINUATION_ROUNDS})")
        payload["keys"] = pending_keys
    print_results(list(rows.values()))
    problems = [f"{r.get('resource_type')} {r.get('resource_name')!r}: {r.get('status')}"
                for r in rows.values() if r.get("status") in FAILED_STATUSES]
    problems += [f"{p.get('resource_type')} {p.get('resource_name')!r}: not processed (importer time budget)" for p in pending]
    problems += [f"release alias for {r.get('resource_type')} {r.get('resource_name')!r}: {r.get('status')} {r.get('error', '')}"
                 for r in releases if r.get("status") != "released"]
    if any(r.get("status") == "skipped" and r.get("reason") == "no export found" for r in rows.values()):
        print(f"  NOTE: the importer did not find a delivered template. Check that SOURCE_ENV ({source_env}) and "
              f"EXPORT_PREFIX ({prefix}) match the importer's SOURCE_ENV and S3 prefix.")
    if pending and atomic:
        print("  NOTE: the importer ran out of time and rolled back; ATOMIC=false lets a promotion continue "
              "across several importer runs (keeping what succeeded).")
    if problems or status != 200:
        fail("the import did not fully succeed; the templates stay in the import bucket for a retry.\n  - "
             + "\n  - ".join(problems or [f"importer returned HTTP {status}"]))


# --------------------------------------------------------------------------
def main():
    mode = env("PROMOTE_MODE").lower() or "apply"
    if mode not in ("plan", "apply"):
        fail(f"PROMOTE_MODE must be plan or apply, not {mode!r}.")
    wanted, change, include_deps, label = resolve_selection()
    dry, atomic = flag("DRY_RUN"), flag("ATOMIC", default=True)
    prefix = (env("EXPORT_PREFIX") or "connect-exports").strip("/")
    source_env = env("SOURCE_ENV") or "dev01"

    index = load_repo()
    if not index:
        fail("no templates found (expected contact-flows/, contact-flow-modules/, views/ in the repository).")
    chosen, notes = select(index, wanted, include_deps)

    print(f"{'Plan' if mode == 'plan' else 'Promote'} {label} to {env('TARGET_ENV')} ({env('TARGET_REGION')})   "
          f"change: {change or '-'}   commit: {env('COMMIT_ID') or '-'}   dry run: {dry}"
          + (f"   atomic: {atomic}" if mode == "apply" else ""))
    for rtype, name in chosen:
        print(f"  {rtype:<20} {name}")
    for note in notes:
        print(f"  NOTE: {note}")
    refuse_unpublished(index, chosen)
    if dry:
        if mode == "plan":
            write_plan_variables(f"{label} -> {env('TARGET_ENV') or '-'}: dry run, {len(chosen)} template(s) "
                                 "listed; the target was not contacted")
        print("Dry run: nothing delivered; the order gate, the approval and the target were not checked.")
        return

    check_delivery_settings()
    check_order_gate(index, chosen)
    target = Target(change)
    if mode == "plan":
        run_plan(target, index, chosen, change, label, source_env, prefix)
        return
    approver = check_approval()
    run_apply(target, index, chosen, change, source_env, prefix, atomic)
    record_promotions(index, chosen, change, approver)
    print("Promotion complete.")


if __name__ == "__main__":
    main()
