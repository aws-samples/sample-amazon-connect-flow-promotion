# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
lambda_handler.py — Contact Flow Exporter (Lambda entry point)

Routes CloudTrail-via-EventBridge Connect events to the exporter: extract the
resource IDs, Describe the resource (the event is only a trigger - its
request content is never exported), then either run a bulk export
(bulk-trigger names) or export the single resource to S3 + Git with the
event's author, time and ID as audit fields.

Trigger source:
  EventBridge rule on ``aws.connect`` / "AWS API Call via CloudTrail" for
  UpdateContactFlowContent, CreateContactFlow, PublishFlowVersion,
  UpdateContactFlowModuleContent, CreateContactFlowModule,
  UpdateViewContent, CreateView. The instance ID always comes from the event.

Delegates to: event_router (routing, IDs, bulk triggers, deletion mirroring),
flow_exporter (Describe, substitution, S3, Git), bulk_exporter (via
event_router), bitbucket_publisher / codecommit_publisher (Git).

Environment variables:
  S3_BUCKET (required), INFRA_ENV (required), S3_PREFIX, AWS_REGION,
  ENABLE_ARN_SUBSTITUTION, STRICT_ARN_SUBSTITUTION, MIRROR_DELETIONS,
  BULK_EXPORT_TRIGGER_NAME, MODULE_BULK_EXPORT_TRIGGER_NAME,
  VIEW_BULK_EXPORT_TRIGGER_NAME, HTTPS_PROXY, HTTP_PROXY, NO_PROXY, LOG_LEVEL,
  BITBUCKET_* (see bitbucket_publisher.py)
  CODECOMMIT_* (see codecommit_publisher.py): CODECOMMIT_REPOSITORY, CODECOMMIT_BRANCH, CODECOMMIT_PUSH_ENABLED

Responsibilities:
  - _setup_proxy_environment      : proxy vars + OVERWRITE NO_PROXY (before boto3 import)
  - _validate_environment         : list missing required env vars
  - _build_response               : uniform {statusCode, body}
  - _audit_text                   : bounded, stripped string from the event (or None)
  - _event_audit                  : changed_by / source_event_time / source_event_id of an event
  - _handle_cloudtrail_event      : CloudTrail event -> bulk or single export
  - handler                       : Lambda entry point
"""

import json
import logging
import os
from typing import Any, Dict, List, Optional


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

from connect_api_client import _get_boto3_clients  # noqa: E402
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


def _handle_cloudtrail_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Export the resource named by a CloudTrail event, or run a bulk trigger.

    The resource is described once and the result reused: the name decides
    whether this is a bulk trigger, and the same triple is handed to
    ``export_resource`` so no second Describe is made.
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
    bulk_summary = _maybe_dispatch_bulk_export(name, instance_id, event_name)
    if bulk_summary is not None:
        return _build_response(200 if bulk_summary["success"] else 207, bulk_summary)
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


def handler(event: Dict[str, Any], context: Optional[Any] = None) -> Dict[str, Any]:
    """Lambda entry point.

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
        return _handle_cloudtrail_event(event)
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
