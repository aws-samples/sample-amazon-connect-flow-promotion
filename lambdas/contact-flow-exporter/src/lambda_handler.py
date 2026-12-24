# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
lambda_handler.py — Contact Flow Exporter (Lambda entry point)

Routes CloudTrail-via-EventBridge Connect events to the exporter: extract the
resource IDs, Describe the resource (the event is only a trigger - its
request content is never exported), then either run a bulk export
(bulk-trigger names) or export the single resource to S3 + Git with the
event's author, time and ID as audit fields.

Trigger sources:
  * EventBridge rule on ``aws.connect`` / "AWS API Call via CloudTrail" for
    UpdateContactFlowContent, CreateContactFlow, PublishFlowVersion,
    UpdateContactFlowModuleContent, CreateContactFlowModule,
    UpdateViewContent, CreateView. The instance ID always comes from the event.
  * Direct invoke ``{"action": "bulk_export", "resource_types": [...]}``
    (optional ``instance_id``, default ``CONNECT_INSTANCE_ID``; all three
    types by default) - the reconciliation schedule, an operator, or this
    function itself continuing a bulk run (``continuation``).

Delegates to: event_router (routing, IDs, bulk triggers, deletion mirroring),
flow_exporter (Describe, substitution, S3, Git), bulk_exporter (via
event_router), bitbucket_publisher / codecommit_publisher (Git).

Every invocation prints exactly one EMF line (``emf_metrics``, dimension
``Function``) with ``ResourcesExported``, ``ExportFailures``,
``GitPublishFailures`` and ``BulkExportIncomplete`` - also when the export
raises, and never in a way that can fail the export. The source stack alarms
on the last three.

Environment variables:
  S3_BUCKET (required), INFRA_ENV (required), S3_PREFIX, AWS_REGION, CONNECT_INSTANCE_ID,
  ENABLE_ARN_SUBSTITUTION, STRICT_ARN_SUBSTITUTION, MIRROR_DELETIONS,
  BULK_EXPORT_TRIGGER_NAME, MODULE_BULK_EXPORT_TRIGGER_NAME,
  VIEW_BULK_EXPORT_TRIGGER_NAME, HTTPS_PROXY, HTTP_PROXY, NO_PROXY, LOG_LEVEL,
  METRICS_NAMESPACE (EMF namespace, default ``ConnectFlowPromotion``),
  AWS_LAMBDA_FUNCTION_NAME (set by Lambda; the metrics' ``Function`` dimension),
  BITBUCKET_* (see bitbucket_publisher.py)
  CODECOMMIT_* (see codecommit_publisher.py): CODECOMMIT_REPOSITORY, CODECOMMIT_BRANCH, CODECOMMIT_PUSH_ENABLED

Responsibilities:
  - _setup_proxy_environment      : proxy vars + OVERWRITE NO_PROXY (before boto3 import)
  - _validate_environment         : list missing required env vars
  - _build_response               : uniform {statusCode, body}
  - _audit_text                   : bounded, stripped string from the event (or None)
  - _event_audit                  : changed_by / source_event_time / source_event_id of an event
  - _bulk_instance_id             : instance of a bulk_export request (payload vs CONNECT_INSTANCE_ID)
  - _handle_bulk_export_request   : validate and run a direct-invoke bulk export
  - _handle_cloudtrail_event      : CloudTrail event -> bulk or single export
  - _route                        : validate the invocation and dispatch it
  - _count                        : non-negative int of a summary counter
  - _invocation_metrics           : the invocation's metric counts from its body or exception
  - _emit_invocation_metrics      : print the one EMF line; never raises
  - handler                       : Lambda entry point
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple


def _setup_proxy_environment() -> None:
    """Configure proxy variables; OVERWRITE ``NO_PROXY`` with the full endpoint list.

    Must run before boto3/botocore are imported - botocore reads proxy settings
    when it is set up, so later changes are ignored by cold-start clients.

    ``HTTPS_PROXY``/``HTTP_PROXY`` are only filled in when unset (each mirrors
    the other). ``NO_PROXY`` is overwritten, NOT extended: a stale value left
    by a previous deployment silently routed Secrets Manager through the
    proxy, which nulls ``aws:sourceVpce`` and the secret's resource policy then
    denies the call. Both ``NO_PROXY`` and ``no_proxy`` are written because
    urllib3 and botocore do not agree on which one they read.
    """
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    if https_proxy and not os.environ.get("HTTP_PROXY"):
        os.environ["HTTP_PROXY"] = http_proxy or https_proxy
    if (http_proxy or https_proxy) and not os.environ.get("HTTPS_PROXY"):
        os.environ["HTTPS_PROXY"] = https_proxy or http_proxy  # type: ignore[assignment]

    region = os.environ.get("AWS_REGION", "us-east-1")
    no_proxy: List[str] = [
        "169.254.169.254",
        "169.254.170.2",
        "localhost",
        "127.0.0.1",
        # Placeholder corporate domains that bypass the proxy: replace with your own.
        ".corp.example.com",
        ".srv.corp.example.com",
        f".s3.{region}.amazonaws.com",
        f"s3.{region}.amazonaws.com",
        f".ssm.{region}.amazonaws.com",
        f"ssm.{region}.amazonaws.com",
        f".dynamodb.{region}.amazonaws.com",
        f"dynamodb.{region}.amazonaws.com",
        f".secretsmanager.{region}.amazonaws.com",
        f"secretsmanager.{region}.amazonaws.com",
    ]
    value = ",".join(no_proxy)
    os.environ["NO_PROXY"] = value
    os.environ["no_proxy"] = value


_setup_proxy_environment()

from botocore.exceptions import ClientError  # noqa: E402

import bulk_exporter  # noqa: E402
import emf_metrics  # noqa: E402
from connect_api_client import _get_boto3_clients  # noqa: E402
from connect_template import PROMOTABLE_TYPES  # noqa: E402
from event_router import (  # noqa: E402
    SUPPORTED_EVENT_NAMES,
    _is_export_excluded,
    _maybe_dispatch_bulk_export,
    determine_resource_type,
    extract_resource_ids,
)
from flow_exporter import GitPublishError, _describe_resource_full, export_resource  # noqa: E402
from resource_resolvers import UnresolvedResourceError  # noqa: E402

logger = logging.getLogger(__name__)
logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

_REQUIRED_ENV = ("S3_BUCKET", "INFRA_ENV")
_EXPORTABLE_TYPES = ("contact_flow", "contact_flow_module", "view")
_MAX_AUDIT_CHARS = 1024
_BULK_ACTION = "bulk_export"
#: The exporter's EMF metrics (keep in sync with ``emf_metrics`` and the source stack's alarms).
_METRIC_NAMES = ("ResourcesExported", "ExportFailures", "GitPublishFailures", "BulkExportIncomplete")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _validate_environment() -> List[str]:
    """Return the names of missing required environment variables.

    Validated per invocation (not at import) so a misconfigured function
    returns a clear 500 instead of failing at cold start with a KeyError.
    """
    return [name for name in _REQUIRED_ENV if not os.environ.get(name, "").strip()]


def _build_response(status: int, body: Dict[str, Any]) -> Dict[str, Any]:
    """Uniform Lambda response; the bulky S3 payload is never echoed back.

    The body is logged (truncated) because EventBridge discards Lambda return
    values - CloudWatch is the only place the outcome is visible.
    """
    body = {k: v for k, v in body.items() if k != "payload"}
    logger.info("Response %s: %s", status, json.dumps(body, default=str)[:2000])
    return {"statusCode": status, "body": body}


def _audit_text(value: Any) -> Optional[str]:
    """A stripped, length-capped string from the event, or None.

    CloudTrail fields are untrusted input that end up in S3 and in commit
    messages; anything that is not a non-empty string is dropped.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:_MAX_AUDIT_CHARS]


def _event_audit(event: Dict[str, Any]) -> Dict[str, Optional[str]]:
    """``changed_by`` / ``source_event_time`` / ``source_event_id`` of a CloudTrail event.

    ``changed_by`` is the caller's ``userIdentity.arn`` (for a console user an
    ``assumed-role/<role>/<session>`` ARN naming the person). The CloudTrail
    ``eventID`` / ``eventTime`` are preferred over the EventBridge envelope's
    ``id`` / ``time`` because CloudTrail event history can be searched by them.
    """
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    identity = detail.get("userIdentity") if isinstance(detail.get("userIdentity"), dict) else {}
    return {
        "changed_by": _audit_text(identity.get("arn")),
        "source_event_time": _audit_text(detail.get("eventTime")) or _audit_text(event.get("time")),
        "source_event_id": _audit_text(detail.get("eventID")) or _audit_text(event.get("id")),
    }


def _bulk_instance_id(event: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """``(instance_id, error)`` of a bulk_export request.

    ``CONNECT_INSTANCE_ID`` is the exporter's own source instance; a payload
    ``instance_id`` must match it when both are set, so an invoker cannot
    export another instance into this environment's folders.
    """
    configured = os.environ.get("CONNECT_INSTANCE_ID", "").strip()
    requested = event.get("instance_id")
    if requested is not None and not (isinstance(requested, str) and _UUID_RE.fullmatch(requested.strip())):
        return None, "instance_id must be a Connect instance ID (UUID)"
    requested = requested.strip() if requested else None
    if configured and requested and requested.lower() != configured.lower():
        return None, "instance_id does not match CONNECT_INSTANCE_ID"
    instance_id = requested or configured
    if not instance_id:
        return None, "instance_id is required (or set CONNECT_INSTANCE_ID on the exporter)"
    return instance_id, None


def _handle_bulk_export_request(event: Dict[str, Any], context: Optional[Any]) -> Dict[str, Any]:
    """Direct invoke ``{"action": "bulk_export", ...}``: validate every field, then run the bulk export.

    The payload is a trust boundary (anyone allowed to invoke the function can
    send one): unknown resource types, a foreign instance or a malformed
    continuation are rejected with 400 before anything is listed.
    """
    types = event.get("resource_types", list(PROMOTABLE_TYPES))
    if not (isinstance(types, list) and types and all(t in _EXPORTABLE_TYPES for t in types)):
        return _build_response(
            400, {"success": False, "error": f"resource_types must be a non-empty list of {list(_EXPORTABLE_TYPES)}"}
        )
    types = list(dict.fromkeys(types))
    instance_id, error = _bulk_instance_id(event)
    if error:
        return _build_response(400, {"success": False, "error": error})
    trigger_name = event.get("trigger_name") or ""
    if not isinstance(trigger_name, str) or len(trigger_name) > _MAX_AUDIT_CHARS:
        return _build_response(400, {"success": False, "error": "trigger_name must be a string"})
    continuation = None
    if event.get("continuation") is not None:
        try:
            continuation = bulk_exporter.parse_continuation(event["continuation"], types)
        except ValueError as exc:
            return _build_response(400, {"success": False, "error": f"invalid continuation: {exc}"})
    logger.info(
        "Bulk export of %s in %s (round %s)", types, instance_id, continuation["round"] if continuation else 1
    )
    run = bulk_exporter.run_bulk_export(
        _get_boto3_clients()[0], instance_id, types, context, "BulkExport", trigger_name, continuation
    )
    return _build_response(200 if run["success"] and not run["incomplete"] else 207, run)


def _handle_cloudtrail_event(
    event: Dict[str, Any], context: Optional[Any] = None, invocation: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Export the resource named by a CloudTrail event, or run a bulk trigger.

    The resource is described once and the result reused: the name decides
    whether this is a bulk trigger, and the same triple is handed to
    ``export_resource`` so no second Describe is made. ``invocation["bulk"]``
    is set before a bulk run starts so the handler's metrics can tell a bulk
    run that raised from a single export that raised.
    """
    detail = event.get("detail") or {}
    event_name = detail.get("eventName", "")
    resource_type, folder = determine_resource_type(event_name)
    if resource_type not in _EXPORTABLE_TYPES:
        return _build_response(
            200, {"success": True, "skipped": True, "reason": f"resource_type {resource_type} not exported"}
        )
    if detail.get("errorCode"):
        # CloudTrail also records REJECTED calls (invalid content, access denied, ...).
        # Nothing changed in Connect, so there is nothing to export - and no ID to extract.
        return _build_response(
            200,
            {
                "success": True,
                "skipped": True,
                "reason": f"failed API call ({detail['errorCode']}); nothing to export",
                "event_name": event_name,
            },
        )
    instance_id, resource_id = extract_resource_ids(detail, resource_type)
    if not instance_id or not resource_id:
        return _build_response(
            400, {"success": False, "error": "Could not extract instance/resource ID", "event_name": event_name}
        )
    connect_client = _get_boto3_clients()[0]
    try:
        resolved = _describe_resource_full(instance_id, resource_id, resource_type, connect_client)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            # Deleted between the event and our Describe - nothing to export.
            return _build_response(404, {"success": False, "error": str(exc), "resource_id": resource_id})
        raise

    name = resolved[1] or ""
    if invocation is not None and _is_export_excluded(name):
        invocation["bulk"] = True  # exactly the names _maybe_dispatch_bulk_export runs a bulk export for
    bulk_summary = _maybe_dispatch_bulk_export(name, instance_id, event_name, context)
    if bulk_summary is not None:
        finished = bulk_summary["success"] and not bulk_summary.get("incomplete")
        return _build_response(200 if finished else 207, bulk_summary)
    if _is_export_excluded(name):
        # Defensive: a trigger-shaped name that dispatched nothing is still never exported.
        return _build_response(200, {"success": True, "skipped": True, "reason": "bulk trigger resource"})

    logger.info("Exporting %s %s (%s) from %s into %s/", resource_type, name, resource_id, event_name, folder)
    result = export_resource(
        event_name,
        resource_type,
        instance_id,
        resource_id,
        connect_client=connect_client,
        resolved=resolved,
        audit=_event_audit(event),
    )
    return _build_response(200, result)


def _route(event: Dict[str, Any], context: Optional[Any], invocation: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the environment and the event, then run the bulk or single export it asks for.

    ``UnresolvedResourceError`` (strict mode) and ``GitPublishError``
    (``GIT_PUBLISH_REQUIRED``, raised after the S3 write) propagate on purpose
    so the invocation fails loudly: Lambda retries it asynchronously and then
    hands it to the DLQ / alarms. Both are logged first with what failed so
    the DLQ message is actionable.
    """
    request_id = getattr(context, "aws_request_id", None)
    missing = _validate_environment()
    if missing:
        logger.error("Missing required environment variables: %s", missing)
        return _build_response(
            500,
            {
                "success": False,
                "error_type": "configuration",
                "error": "Missing required environment variables",
                "missing": missing,
            },
        )
    if isinstance(event, dict) and "action" in event:
        if event.get("action") != _BULK_ACTION:
            logger.warning("Ignoring unsupported action: %s", str(event.get("action"))[:200])
            return _build_response(400, {"success": False, "error": "Unsupported action"})
        invocation["bulk"] = True
        return _handle_bulk_export_request(event, context)
    detail = event.get("detail") if isinstance(event, dict) else None
    if not (
        isinstance(event, dict)
        and event.get("source") == "aws.connect"
        and isinstance(detail, dict)
        and detail.get("eventName") in SUPPORTED_EVENT_NAMES
    ):
        logger.warning("Ignoring unsupported event: %s", json.dumps(event, default=str)[:1000])
        return _build_response(400, {"success": False, "error": "Unsupported event"})
    logger.info("Handling %s (request %s, event %s)", detail.get("eventName"), request_id, event.get("id"))
    try:
        return _handle_cloudtrail_event(event, context, invocation)
    except UnresolvedResourceError as exc:
        logger.error(
            "Export failed in strict mode: placeholder=%s resource=%s instance=%s: %s",
            getattr(exc, "token", None),
            getattr(exc, "resource_id", None),
            getattr(exc, "instance_id", None),
            exc,
        )
        raise
    except GitPublishError as exc:
        logger.error("Export failed: %s (raised for an async retry; GIT_PUBLISH_REQUIRED=true)", exc)
        raise


def _count(value: Any) -> int:
    """Non-negative int of a summary counter; anything that is not a number counts 0."""
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _invocation_metrics(body: Any, error: Optional[BaseException], bulk: bool) -> Dict[str, int]:
    """The invocation's metric counts, from its response body or from the exception it raises.

    * ``ResourcesExported`` - resources whose S3 object was written in this
      invocation, including those whose Git publish failed afterwards (S3 is
      the system of record);
    * ``ExportFailures`` - resources that were NOT written: bulk per-item
      failures other than Git, or a single export that raised before its S3
      write (strict mode, Describe or S3 errors). A raised ``GitPublishError``
      is counted under ``GitPublishFailures`` instead, as in a bulk run;
    * ``GitPublishFailures`` - configured publishers that failed (per
      resource, manifest and deletion mirroring), CAPTCHA lockouts included;
    * ``BulkExportIncomplete`` - 1 when a bulk run ended before the end of its
      inventory and NO continuation was scheduled (disabled, invoke failed,
      round limit, or the run raised), and when a ``bulk_export`` request was
      rejected (a reconciliation schedule without a usable instance would
      otherwise fail every day with nothing but a 400 in the logs). A run
      that handed over to its continuation is normal on large instances and
      counts 0, so the alarm only fires when the inventory will not be
      fully exported.
    """
    metrics = dict.fromkeys(_METRIC_NAMES, 0)
    if isinstance(error, GitPublishError):
        metrics.update(ResourcesExported=1, GitPublishFailures=_count(error.failures))
    elif error is not None:
        metrics["BulkExportIncomplete" if bulk else "ExportFailures"] = 1
    elif bulk and not (isinstance(body, dict) and body.get("bulk")):
        metrics["BulkExportIncomplete"] = 1  # a bulk request that never ran
    elif isinstance(body, dict) and body.get("bulk"):
        continuation = body.get("continuation") if isinstance(body.get("continuation"), dict) else {}
        metrics.update(
            ResourcesExported=_count(body.get("s3_written")),
            ExportFailures=_count(body.get("export_failures")),
            GitPublishFailures=_count(body.get("git_publish_failures")),
            BulkExportIncomplete=int(bool(body.get("incomplete")) and not continuation.get("sent")),
        )
    elif isinstance(body, dict) and body.get("success") and body.get("s3_key"):
        metrics.update(ResourcesExported=1, GitPublishFailures=_count(body.get("git_publish_failures")))
    return metrics


def _emit_invocation_metrics(response: Any, error: Optional[BaseException], bulk: bool) -> None:
    """Print the invocation's one EMF line; never raises - metrics must not fail (or mask) an export."""
    try:
        body = response.get("body") if isinstance(response, dict) else None
        emf_metrics.emit(_invocation_metrics(body, error, bulk))
    except Exception as exc:  # noqa: BLE001 - metrics are diagnostics
        logger.warning("Could not emit the export metrics: %s", exc)


def handler(event: Dict[str, Any], context: Optional[Any] = None) -> Dict[str, Any]:
    """Lambda entry point: ``_route`` the invocation, then emit its metrics whatever the outcome.

    The metrics are emitted before an exception propagates, so a failed
    export is counted even though Lambda only sees the error.
    """
    invocation: Dict[str, Any] = {"bulk": False}
    response: Optional[Dict[str, Any]] = None
    error: Optional[BaseException] = None
    try:
        response = _route(event, context, invocation)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        _emit_invocation_metrics(response, error, invocation["bulk"])
