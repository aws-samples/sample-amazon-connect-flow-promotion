#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Promote selected Connect flows / modules / views from a repository checkout
into ONE target environment.

Run by the pipeline's CodeBuild step (and runnable by hand from a checkout of the
repository). It never talks to the source environment: it reads the exported
templates in the working directory, assumes the target environment's promotion
role, delivers the selected templates to that environment's import bucket, and
invokes that environment's importer once - so modules/views and the flows that
use them are resolved in one dependency graph.

Selection (RESOURCES): comma-separated resource names as shown in Connect, or
ALL. An empty selection fails on purpose - nothing is promoted by accident.

Environment variables
  RESOURCES              names to promote, e.g. "Main IVR,Greeting module,Agent view" | ALL
  CHANGE_ID              change / ticket reference, recorded by the importer
  DRY_RUN                "true" = print the plan, deliver nothing (default false)
  INCLUDE_DEPENDENCIES   "true" = also promote modules/views/flows the selection
                         references (default false: you ship exactly what you approved)
  SOURCE_ENV             source environment name (the importer's SOURCE_ENV)
  TARGET_ENV             target environment name (for log lines)
  TARGET_REGION          region of the target environment
  PROMOTION_ROLE_ARN     role to assume in the target account
  IMPORT_BUCKET          target import bucket
  EXPORT_PREFIX          key prefix (default connect-exports)
  IMPORTER_FUNCTION      target importer Lambda name
"""

import base64
import glob
import json
import os
import re
import sys

FOLDERS = ("contact-flow-modules", "views", "contact-flows")  # dependency-friendly order
TYPE_FOLDER = {"contact_flow_module": "contact-flow-modules", "view": "views", "contact_flow": "contact-flows"}
PLACEHOLDER = re.compile(r"\$\{(contact_flow_module|view|contact_flow)_([A-Za-z0-9_-]+)\}")


REQUIRED_FOR_DELIVERY = ("TARGET_REGION", "PROMOTION_ROLE_ARN", "IMPORT_BUCKET", "IMPORTER_FUNCTION")


def env(name, default=""):
    return os.environ.get(name, default).strip()


def check_delivery_settings():
    """Fail with an actionable message before any AWS call when a setting is missing."""
    missing = [name for name in REQUIRED_FOR_DELIVERY if not env(name)]
    if missing:
        sys.exit(f"ERROR: missing environment variable(s): {', '.join(missing)}. "
                 "The pipeline stack sets them on the CodeBuild project; set them yourself when running by hand.")


def decode(token):
    """Reverse the exporter's base64 key encoding."""
    raw = token.replace("_eq_", "=").replace("_plus_", "+").replace("_slash_", "/")
    try:
        return base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        return raw


def load_repo():
    """{(resource_type, name): (path, document)} for every template in the checkout."""
    index = {}
    for folder in FOLDERS:
        for path in sorted(glob.glob(os.path.join(folder, "*.json"))):
            with open(path, encoding="utf-8") as handle:
                document = json.load(handle)
            index[(document.get("resource_type"), document.get("resource_name"))] = (path, document)
    return index


def dependencies(document):
    """Resources of the three promotable types a template references."""
    found = set()
    for kind, encoded in PLACEHOLDER.findall(json.dumps(document.get("content"))):
        found.add((kind, decode(encoded)))
    return found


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
            sys.exit(f"ERROR: not found in the repository: {missing}. Names are matched exactly as shown in Connect.")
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


def main():
    wanted = [n.strip() for n in env("RESOURCES").split(",") if n.strip()]
    if not wanted:
        sys.exit("ERROR: RESOURCES is empty. List the flows/modules/views to promote (comma separated) or ALL.")
    if wanted != ["ALL"] and "ALL" in wanted:
        sys.exit("ERROR: ALL cannot be combined with other names.")
    change, dry = env("CHANGE_ID"), env("DRY_RUN").lower() == "true"
    if change.lower() in ("n/a", "none", "-"):
        change = ""
    prefix = (env("EXPORT_PREFIX") or "connect-exports").strip("/")
    source_env = env("SOURCE_ENV") or "dev01"

    index = load_repo()
    if not index:
        sys.exit("ERROR: no templates found (expected contact-flows/, contact-flow-modules/, views/ in the repository).")
    chosen, notes = select(index, wanted, env("INCLUDE_DEPENDENCIES").lower() == "true")

    print(f"Promote to {env('TARGET_ENV')} ({env('TARGET_REGION')})   change: {change or '-'}   dry run: {dry}")
    for rtype, name in chosen:
        print(f"  {rtype:<20} {name}")
    for note in notes:
        print(f"  NOTE: {note}")
    if dry:
        print("Dry run: nothing delivered.")
        return

    check_delivery_settings()
    import boto3
    from botocore.config import Config

    creds = boto3.client("sts").assume_role(
        RoleArn=env("PROMOTION_ROLE_ARN"),
        RoleSessionName=("promote-" + (re.sub(r"[^\w+=,.@-]", "-", change) or "manual"))[:64],
    )["Credentials"]
    kw = dict(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=env("TARGET_REGION"),
    )
    s3 = boto3.client("s3", **kw)
    for rtype, name in chosen:
        path, document = index[(rtype, name)]
        key = f"{prefix}/{TYPE_FOLDER[rtype]}/{source_env}/{os.path.basename(path)}"
        s3.put_object(
            Bucket=env("IMPORT_BUCKET"),
            Key=key,
            Body=(json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            ServerSideEncryption="AES256",
            ContentType="application/json",
        )
        print(f"delivered s3://{env('IMPORT_BUCKET')}/{key}")

    payload = {
        "source_env": source_env,
        "bucket": env("IMPORT_BUCKET"),
        "flow_names": [name for _, name in chosen],
        "change_id": change or None,
    }
    lam = boto3.client("lambda", config=Config(read_timeout=900, retries={"max_attempts": 0}), **kw)
    response = lam.invoke(FunctionName=env("IMPORTER_FUNCTION"), Payload=json.dumps(payload).encode())
    result = json.loads(response["Payload"].read() or b"{}")
    body = result.get("body", result)
    if isinstance(body, str):
        body = json.loads(body)
    print(f"importer: HTTP {result.get('statusCode')}  imported={body.get('imported')} "
          f"failed={body.get('failed')} skipped={body.get('skipped')}")
    for item in body.get("results", []):
        detail = item.get("error") or item.get("reason") or ""
        print(f"  {item.get('resource_type', '-'):<20} {item.get('resource_name')}: {item.get('status')} {detail}")
    # "skipped" means the importer could not find a template this run has just
    # delivered (usually SOURCE_ENV / EXPORT_PREFIX differ from the importer's
    # settings). The approved selection was not promoted, so the build fails.
    skipped = [item.get("resource_name") for item in body.get("results", []) if item.get("status") == "skipped"]
    if skipped:
        print(f"  NOTE: not found by the importer: {skipped}. Check that SOURCE_ENV ({source_env}) and "
              f"EXPORT_PREFIX ({prefix}) match the importer's SOURCE_ENV and S3 prefix.")
    if response.get("FunctionError") or (result.get("statusCode") or 200) >= 400 or body.get("failed") or body.get("skipped"):
        sys.exit("ERROR: the import did not fully succeed; the templates stay in the import bucket for a retry.")
    print("Promotion complete.")


if __name__ == "__main__":
    main()
