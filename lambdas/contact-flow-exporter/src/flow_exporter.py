# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
flow_exporter.py — Contact Flow Exporter

Single-resource export pipeline: Describe → substitute → write S3 → archive
superseded versions → push Git.

Content always comes from Describe on the BARE resource ID, never from the
CloudTrail event. The event only says which resource changed: Lambda's async
retries can deliver events late and out of order, and an event's request
content would then overwrite a newer save with an older one. Describe at
processing time returns the resource's current state (the exporter runs with
reserved concurrency 1), so late or reordered events converge on it. The bare
ID returns the PUBLISHED content once a resource has been published; a
``$SAVED`` draft on top of it is never exported. A resource that was never
published exports its saved content with ``status: SAVED``, which the
importer and the pipeline refuse unless explicitly allowed.

Every export is a template schema v2 (``connect_template``): ``schema_version``,
``status`` and a decoded ``references`` block, plus the audit fields
``changed_by`` / ``source_event_time`` / ``source_event_id`` of the event that
triggered it. S3 is the system of record and is written first; the Git push
follows. The promotion pipeline promotes from Git, so a failed push must not
be silent: with ``GIT_PUBLISH_REQUIRED`` (default) a configured publisher that
fails raises ``GitPublishError`` after the S3 write, and Lambda's async
retries and the DLQ take over. A Bitbucket CAPTCHA lockout is the exception -
retries cannot clear it (they extend it) - and is only reported.
``bulk_exporter`` reuses this pipeline, so single and bulk exports produce
identical documents.

Each save writes ``<stem>_<timestamp>.json``. After the write, OLDER versions
of the same resource are moved to
``<ARCHIVE_ROOT>/superseded/<YYYY/MM/DD>/<key>`` so the export prefix holds
the current version of each resource instead of growing without bound (every
importer listing pays for each object under it). Newer objects are never
touched, and archiving never fails an export.

Environment variables (besides the handler's):
  ARCHIVE_ROOT                : archive key root (default ``archive``; the importer skips it)
  ARCHIVE_SUPERSEDED_EXPORTS  : ``true``/``false`` (default ``true``)
  GIT_PUBLISH_REQUIRED        : ``true``/``false`` (default ``true``) - raise when a configured publisher fails

Responsibilities:
  - export_resource          : the full pipeline for one resource
  - GitPublishError          : a required Git publish failed after the S3 write
  - _publish_failed          : True for a failed (not skipped) publisher result
  - _describe_resource_full  : Describe content + name + type info + status
  - _describe_bare_or_saved  : bare-ID Describe; ``$SAVED`` only when nothing was ever published
  - _status_of               : normalise Connect's Status to PUBLISHED | SAVED
  - _archive_root             : validated ``ARCHIVE_ROOT`` (None when archiving is off or unsafe)
  - _archive_superseded       : move older versions of the exported resource; never raises
  - _parse_json_content      : Connect returns Content as a JSON string
  - _apply_substitutions     : tokenise environment-specific references
  - _push_to_bitbucket_logged  : Git push with outcome logging
  - _push_to_codecommit_logged : CodeCommit push with outcome logging
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import boto3
from botocore.exceptions import ClientError

from arn_substitution import (
    extract_substituted_variables,
    substitute_all_arns,
    substitute_view_template_data_table_ids,
    template_references,
)
from bitbucket_publisher import push_to_bitbucket
from codecommit_publisher import push_to_codecommit
from connect_api_client import (
    _describe_contact_flow_module_with_retry,
    _describe_contact_flow_with_retry,
    _describe_view_with_retry,
    _get_boto3_clients,
)
from connect_template import FOLDERS as _TEMPLATE_FOLDERS
from connect_template import SCHEMA_VERSION, STATUS_PUBLISHED, STATUS_SAVED, name_match_key, s3_key_stem
from retry_utils import retry_operation

logger = logging.getLogger(__name__)

#: Resource type -> S3 sub-folder (the shared contract in ``connect_template``).
FOLDERS: Dict[str, str] = dict(_TEMPLATE_FOLDERS)
_FALSEY = ("false", "0", "no", "off")
_SAVED_QUALIFIER = ":$SAVED"

#: Error codes with which a bare-ID Describe says "this resource has no published
#: content". DescribeView documents an error for an unpublished view (the code is
#: not specified, so the plausible ones are listed); DescribeContactFlow has a
#: dedicated exception. Only these codes trigger the ``$SAVED`` read - a deleted
#: resource fails that read too, and the original error is raised.
_NEVER_PUBLISHED_CODES: Dict[str, Tuple[str, ...]] = {
    "contact_flow": ("ContactFlowNotPublishedException",),
    "view": ("ResourceNotFoundException", "InvalidRequestException", "InvalidParameterException"),
}

_DESCRIBERS: Dict[str, Callable[[Any, str, str], Dict[str, Any]]] = {
    "contact_flow": _describe_contact_flow_with_retry,
    "contact_flow_module": _describe_contact_flow_module_with_retry,
    "view": _describe_view_with_retry,
}

#: ``<stem>_<YYYYMMDDTHHMMSSZ>.json`` - the exporter's object name (and the importer's parser).
_TIMESTAMPED_NAME = re.compile(r"^(?P<stem>.+)_(?P<ts>\d{8}T\d{6}Z)\.json$")
#: Upper bound of objects moved per export. A resource that accumulated
#: thousands of versions before archiving existed is drained over several
#: exports instead of one export running into the Lambda timeout.
_MAX_SUPERSEDED_PER_EXPORT = 100

#: Audit fields copied from the triggering event into the S3 payload.
_AUDIT_FIELDS = ("changed_by", "source_event_time", "source_event_id")

#: Publisher failure that retries cannot fix (retrying extends the lockout); never raised.
_UNRETRYABLE_GIT_ERRORS = ("bitbucket_account_locked",)

#: Lazy S3 client singleton (cold-start cost paid only when an export happens).
_S3_CLIENT: Optional[Any] = None


class GitPublishError(Exception):
    """A configured Git publisher failed after the S3 export was written (``GIT_PUBLISH_REQUIRED``).

    ``result`` is the export result (the S3 object exists); ``failures`` is the
    number of publishers that failed, for the ``GitPublishFailures`` metric.
    """

    def __init__(self, message: str, result: Dict[str, Any]) -> None:
        super().__init__(message)
        self.result = result
        self.failures = int(result.get("git_publish_failures") or 0)


def _parse_json_content(raw: Any) -> Any:
    """Connect returns Content as a JSON string; parse so substitution sees structure.

    Empty strings become ``{}``. Unparseable content is exported as raw text
    rather than dropped: the registry pass still tokenises ARNs inside it,
    and an operator can see exactly what Connect returned.
    """
    if raw is None:
        return {}
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            logger.warning("Content is not valid JSON; exporting as raw text")
            return raw
    return raw


def _status_of(raw: Any) -> str:
    """Connect's ``Status`` as ``PUBLISHED`` or ``SAVED``.

    Absent means published (the readers' rule for templates without a
    status; Connect returns it for every current resource). An unknown value
    fails closed to ``SAVED`` so it can never be promoted by accident.
    """
    if raw in (None, ""):
        return STATUS_PUBLISHED
    value = str(raw).strip().upper()
    if value in (STATUS_PUBLISHED, STATUS_SAVED):
        return value
    logger.warning("Unknown Connect status %r; recording it as %s", raw, STATUS_SAVED)
    return STATUS_SAVED


def _describe_bare_or_saved(
    resource_type: str, connect_client: Any, instance_id: str, resource_id: str
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Describe the bare resource ID; returns ``(data, forced_status)``.

    The bare ID is the published content once a resource has been published,
    so a draft saved on top of it is never read. Only when Connect says the
    resource has NO published content (see ``_NEVER_PUBLISHED_CODES``) is the
    ``$SAVED`` content read, and it is then recorded as ``SAVED`` whatever the
    response says - there is nothing published it could be.
    """
    describe = _DESCRIBERS[resource_type]
    try:
        return describe(connect_client, instance_id, resource_id), None
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code not in _NEVER_PUBLISHED_CODES.get(resource_type, ()):
            raise
        try:
            data = describe(connect_client, instance_id, f"{resource_id}{_SAVED_QUALIFIER}")
        except ClientError as saved_exc:
            logger.info("%s %s: $SAVED read after %s also failed: %s", resource_type, resource_id, code, saved_exc)
            raise exc from None
        logger.info(
            "%s %s has never been published (%s); exporting its saved content as SAVED",
            resource_type,
            resource_id,
            code,
        )
        return data, STATUS_SAVED


def _describe_resource_full(
    instance_id: str, resource_id: str, resource_type: str, connect_client: Any
) -> Tuple[Any, Optional[str], Dict[str, Any]]:
    """Describe a resource and return ``(content, name, resource_info)``.

    ``resource_info`` differs per type and feeds the S3 payload and Git file:
    flows carry the SPECIFIC ``contact_flow_type`` (an AGENT_HOLD flow
    imported as CONTACT_FLOW fails), modules carry ``module_settings`` and
    ``external_invocation_configuration`` (read from the same Describe
    response - one call, both extras), every type carries its ``status``.
    """
    if resource_type not in _DESCRIBERS:
        raise ValueError(f"Unsupported resource_type: {resource_type}")
    data, forced_status = _describe_bare_or_saved(resource_type, connect_client, instance_id, resource_id)
    info: Dict[str, Any] = {
        "description": data.get("Description") or "",
        "state": data.get("State"),
        "status": forced_status or _status_of(data.get("Status")),
        "arn": data.get("Arn"),
        "content_source": "describe_api",
    }
    if resource_type == "contact_flow":
        info["contact_flow_type"] = data.get("Type") or "CONTACT_FLOW"
        return _parse_json_content(data.get("Content")), data.get("Name"), info
    if resource_type == "contact_flow_module":
        info["contact_flow_type"] = "CONTACT_FLOW_MODULE"
        info["module_settings"] = data.get("Settings")
        info["external_invocation_configuration"] = data.get("ExternalInvocationConfiguration")
        return _parse_json_content(data.get("Content")), data.get("Name"), info
    info.update({"contact_flow_type": "VIEW", "state": None, "view_type": data.get("Type")})
    return data.get("Content") or {}, data.get("Name"), info


def _archive_root() -> Optional[str]:
    """``ARCHIVE_ROOT`` without surrounding slashes; None when archiving is disabled or the root is unsafe.

    A root with ``..`` segments is refused rather than normalised: the archive
    must stay a plain key prefix the importer's listings can exclude.
    """
    if os.environ.get("ARCHIVE_SUPERSEDED_EXPORTS", "true").strip().lower() in _FALSEY:
        return None
    root = os.environ.get("ARCHIVE_ROOT", "archive").strip().strip("/")
    if not root or any(part in ("", ".", "..") for part in root.split("/")):
        logger.warning("ARCHIVE_ROOT %r is not a usable key prefix; superseded exports are not archived", root)
        return None
    return root


def _archive_superseded(s3_client: Any, bucket: str, key: str, stem: str, timestamp: str) -> Dict[str, Any]:
    """Move OLDER exports of the same resource under ``<root>/superseded/<YYYY/MM/DD>/``; never raises.

    "Same resource" is the same ``<folder>/<env>/<instance>/`` directory and
    the same stem (compared with ``connect_template.name_match_key``, the rule
    the importer uses to select versions); "older" is a strictly earlier
    timestamp suffix, so this export's own object and anything newer - for
    example from an export that overtook this one - stay. Each move is a copy
    (SSE-S3) followed by a delete; a failure leaves that object in place for
    the next export to retry.
    """
    root = _archive_root()
    if root is None:
        return {"skipped": True, "archived": [], "failed": []}
    directory = key.rsplit("/", 1)[0]
    wanted = name_match_key(stem)
    date_path = f"{timestamp[0:4]}/{timestamp[4:6]}/{timestamp[6:8]}"
    older: List[str] = []
    try:
        token: Optional[str] = None
        while True:
            kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": f"{directory}/{stem}", "Delimiter": "/"}
            if token:
                kwargs["ContinuationToken"] = token
            page = retry_operation(s3_client.list_objects_v2, operation_name="s3:ListObjectsV2", **kwargs)
            for item in page.get("Contents", []) or []:
                match = _TIMESTAMPED_NAME.match(item["Key"][len(directory) + 1 :])
                if match and name_match_key(match.group("stem")) == wanted and match.group("ts") < timestamp:
                    older.append(item["Key"])
            token = page.get("NextContinuationToken")
            if not token:
                break
    except Exception as exc:  # noqa: BLE001 - archiving is housekeeping; the export already succeeded
        logger.warning("Could not list superseded exports of %s: %s", key, exc)
        return {"archived": [], "failed": [], "error": str(exc)}

    older.sort()
    if len(older) > _MAX_SUPERSEDED_PER_EXPORT:
        logger.info(
            "%s superseded export(s) of %s; archiving the oldest %s now, the rest on later exports",
            len(older),
            key,
            _MAX_SUPERSEDED_PER_EXPORT,
        )
    archived: List[str] = []
    failed: List[str] = []
    for old_key in older[:_MAX_SUPERSEDED_PER_EXPORT]:
        target = f"{root}/superseded/{date_path}/{old_key}"
        try:
            retry_operation(
                s3_client.copy_object,
                operation_name="s3:CopyObject",
                Bucket=bucket,
                Key=target,
                CopySource={"Bucket": bucket, "Key": old_key},
                ServerSideEncryption="AES256",
            )
            retry_operation(s3_client.delete_object, operation_name="s3:DeleteObject", Bucket=bucket, Key=old_key)
            archived.append(old_key)
        except Exception as exc:  # noqa: BLE001 - one object must not stop the others or the export
            logger.warning("Could not archive superseded export %s: %s", old_key, exc)
            failed.append(old_key)
    if archived:
        logger.info("Archived %s superseded export(s) of %s under %s/superseded/", len(archived), stem, root)
    return {"archived": archived, "failed": failed}


def _apply_substitutions(content: Any, resource_type: str, instance_id: str) -> Tuple[Any, Dict[str, int]]:
    """Tokenise environment-specific references (or pass through when disabled).

    Views first get the dedicated Data Table template pass (template bodies
    are free-form and only *known* Data Table UUIDs may be touched), then the
    full engine for ARNs in view actions. Counts from both are merged.
    """
    if os.environ.get("ENABLE_ARN_SUBSTITUTION", "true").strip().lower() in _FALSEY:
        logger.info("ENABLE_ARN_SUBSTITUTION=false - exporting %s content unmodified", resource_type)
        return content, {}
    if resource_type == "view":
        content, dt_count = substitute_view_template_data_table_ids(content, instance_id=instance_id)
        content, counts = substitute_all_arns(content, instance_id=instance_id, resource_type=resource_type)
        if dt_count:
            counts = dict(counts)
            counts["data_table"] = counts.get("data_table", 0) + dt_count
        return content, counts
    return substitute_all_arns(content, instance_id=instance_id, resource_type=resource_type)


def _publish_failed(result: Optional[Dict[str, Any]]) -> bool:
    """True when a publisher was configured and failed (a skip - disabled / not configured - is not a failure)."""
    return bool(result) and not result.get("success") and not result.get("skipped")


def _push_to_bitbucket_logged(
    resource_type: str, resource_name: str, payload: Dict[str, Any], instance_id: str, env_name: str
) -> Dict[str, Any]:
    """Push to Git and log the outcome at the right level; never raises.

    A CAPTCHA lockout is ERROR (needs a human), other failures WARNING (S3 is
    already written), skips DEBUG (push disabled / not configured).
    """
    result = push_to_bitbucket(resource_type, resource_name, payload, instance_id, env_name)
    if result.get("success"):
        logger.info(
            "Git push for %s %s: changed=%s commit=%s",
            resource_type,
            resource_name,
            result.get("changed"),
            result.get("commit"),
        )
    elif result.get("skipped"):
        logger.debug("Git push for %s skipped: %s", resource_name, result.get("reason"))
    elif result.get("error_type") == "bitbucket_account_locked":
        logger.error("Git push for %s blocked: Bitbucket account locked (S3 export succeeded)", resource_name)
    else:
        logger.warning("Git push failed for %s (S3 export succeeded): %s", resource_name, result.get("error"))
    return result


def _push_to_codecommit_logged(
    resource_type: str, resource_name: str, payload: Dict[str, Any], instance_id: str, env_name: str
) -> Dict[str, Any]:
    """Push to AWS CodeCommit and log the outcome at the right level; never raises.

    Failures are WARNING (S3 is already written), skips DEBUG (push disabled /
    not configured).
    """
    result = push_to_codecommit(resource_type, resource_name, payload, instance_id, env_name)
    if result.get("success"):
        logger.info(
            "CodeCommit push for %s %s: changed=%s commit=%s",
            resource_type,
            resource_name,
            result.get("changed"),
            result.get("commit"),
        )
    elif result.get("skipped"):
        logger.debug("CodeCommit push for %s skipped: %s", resource_name, result.get("reason"))
    else:
        logger.warning("CodeCommit push failed for %s (S3 export succeeded): %s", resource_name, result.get("error"))
    return result


def export_resource(
    event_name: str,
    resource_type: str,
    instance_id: str,
    resource_id: str,
    connect_client: Any = None,
    timestamp: Optional[str] = None,
    resolved: Optional[Tuple[Any, Optional[str], Dict[str, Any]]] = None,
    audit: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    """Export one resource: Describe -> substitution -> S3 (system of record) -> Git.

    ``resolved`` lets the caller pass the ``(content, name, info)`` triple of
    ``_describe_resource_full`` it has already fetched (the handler needs the
    name first to detect bulk triggers) so no second Describe is made.
    ``audit`` carries ``changed_by`` / ``source_event_time`` /
    ``source_event_id`` of the triggering event (absent for bulk exports).
    Raises ``UnresolvedResourceError`` in strict mode - deliberately loud,
    since a template that silently references the source environment is
    worse than no template - and ``GitPublishError`` (after the S3 write and
    after BOTH publishers ran) when ``GIT_PUBLISH_REQUIRED`` is on and a
    configured publisher failed for a reason a retry can fix.
    """
    global _S3_CLIENT
    if connect_client is None:
        connect_client = _get_boto3_clients()[0]
    raw_content, name, info = resolved or _describe_resource_full(
        instance_id, resource_id, resource_type, connect_client
    )
    name = name or resource_id
    folder = FOLDERS[resource_type]
    ts = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if isinstance(raw_content, dict) and resource_type != "view" and not raw_content.get("Actions"):
        logger.warning("%s %s has no Actions - exporting anyway", resource_type, name)

    content, counts = _apply_substitutions(raw_content, resource_type, instance_id)
    placeholders = extract_substituted_variables(content) if counts else []
    module_settings = info.get("module_settings") if resource_type == "contact_flow_module" else None
    audit = audit or {}
    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event_name": event_name,
        "resource_type": resource_type,
        "instance_id": instance_id,
        "resource_id": resource_id,
        "resource_name": name,
        "exported_at": ts,
        "status": info.get("status") or STATUS_PUBLISHED,
        "arn_substitution_enabled": os.environ.get("ENABLE_ARN_SUBSTITUTION", "true").strip().lower() not in _FALSEY,
        "arn_substitutions": counts,
        "content_source": info.get("content_source", "describe_api"),
        "contact_flow_type": info.get("contact_flow_type"),
        "description": info.get("description") or "",
        "references": template_references(content, module_settings),
        **{field: audit.get(field) for field in _AUDIT_FIELDS},
        "content": content,
    }
    if resource_type == "contact_flow_module":
        payload["module_settings"] = module_settings
        payload["external_invocation_configuration"] = info.get("external_invocation_configuration")

    prefix = os.environ.get("S3_PREFIX", "connect-exports").strip("/")
    env_name = os.environ["INFRA_ENV"]
    stem = s3_key_stem(name)
    key = "/".join(([prefix] if prefix else []) + [folder, env_name, instance_id, f"{stem}_{ts}.json"])
    if _S3_CLIENT is None:
        _S3_CLIENT = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    # The export object is the system of record: retry transient S3 errors
    # (throttling, 5xx, timeouts) like every Connect call. Same key on retry.
    retry_operation(
        _S3_CLIENT.put_object,
        operation_name="s3:PutObject",
        Bucket=os.environ["S3_BUCKET"],
        Key=key,
        Body=json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"),
        ContentType="application/json",
        ServerSideEncryption="AES256",
    )
    superseded = _archive_superseded(_S3_CLIENT, os.environ["S3_BUCKET"], key, stem, ts)
    logger.info(
        "Exported %s %s (%s) to s3://%s/%s (%s substitution(s), %s distinct placeholder(s), changed_by=%s)",
        resource_type,
        name,
        payload["status"],
        os.environ.get("S3_BUCKET"),
        key,
        sum(counts.values()),
        len(placeholders),
        payload["changed_by"],
    )

    git_result = _push_to_bitbucket_logged(resource_type, name, payload, instance_id, env_name)
    codecommit_result = _push_to_codecommit_logged(resource_type, name, payload, instance_id, env_name)
    publishers = (("bitbucket", git_result), ("codecommit", codecommit_result))
    failed = {label: r for label, r in publishers if _publish_failed(r)}
    result = {
        "success": True,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "resource_name": name,
        "status": payload["status"],
        "s3_key": key,
        "arn_substitutions": counts,
        "content_source": payload["content_source"],
        "superseded_archived": len(superseded["archived"]),
        "git": git_result,
        "codecommit": codecommit_result,
        "git_publish_failures": len(failed),
        "payload": payload,
    }
    blocking = sorted(label for label, r in failed.items() if r.get("error_type") not in _UNRETRYABLE_GIT_ERRORS)
    if blocking and os.environ.get("GIT_PUBLISH_REQUIRED", "true").strip().lower() not in _FALSEY:
        raise GitPublishError(
            f"Git publish failed for {resource_type} {name!r} ({', '.join(blocking)}); "
            f"the S3 export s3://{os.environ['S3_BUCKET']}/{key} was written",
            result,
        )
    return result
