# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
SNS Notifier for Contact Flow Importer

Result notifications for import runs. Notifications are best-effort: a failed
publish is logged and never changes the import outcome (the import has
already happened by then). Messages are plain text built from sections so
they read well in email and chat subscriptions; ``SNS_NOTIFICATION_TOPIC_ARN``
unset disables SNS entirely.

Responsibilities:
  - _get_sns_client           : lazy SNS client (module singleton)
  - _publish_sns_notification : publish one message (size-trimmed, never raises)
  - _notify_batch_results     : batch completion / failures / dummy references
  - _format_result_line       : one line per resource result
  - _append_section           : add a titled section to a message
"""

import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_SUBJECT_MAX = 100  # SNS hard limit
_MESSAGE_MAX = 250_000  # stay under SNS's 256 KB
_SECTION_LINES_MAX = 200
_SNS_CLIENT: Optional[Any] = None


def _get_sns_client() -> Any:
    """Lazy SNS client (module singleton; tests assign ``_SNS_CLIENT`` directly)."""
    global _SNS_CLIENT
    if _SNS_CLIENT is None:
        import boto3

        _SNS_CLIENT = boto3.client("sns", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _SNS_CLIENT


def _publish_sns_notification(subject: str, message: str) -> bool:
    """Publish ``message``; returns success. Never raises.

    The topic comes from ``SNS_NOTIFICATION_TOPIC_ARN`` - the name Terraform
    sets. Oversized messages are truncated with a pointer to CloudWatch
    rather than failing the publish.
    """
    topic = os.environ.get("SNS_NOTIFICATION_TOPIC_ARN", "").strip()
    if not topic:
        logger.debug("SNS_NOTIFICATION_TOPIC_ARN not set; notification skipped: %s", subject)
        return False
    if len(message) > _MESSAGE_MAX:
        message = message[: _MESSAGE_MAX - 80] + "\n\n... truncated - see CloudWatch Logs for the full result"
    try:
        _get_sns_client().publish(TopicArn=topic, Subject=subject[:_SUBJECT_MAX], Message=message)
        return True
    except Exception as exc:  # noqa: BLE001 - notifications must not break imports
        logger.error("SNS publish to %s failed: %s", topic, exc)
        return False


def _format_result_line(result: Dict[str, Any]) -> str:
    """``[STATUS] type name (pass N) - detail`` for one resource result.

    The detail is the error for failures and the number of dummy references
    for imports that used them - the two things an operator acts on.
    """
    status = str(result.get("status") or "unknown").upper()
    name = result.get("resource_name") or result.get("key") or "?"
    line = f"[{status}] {result.get('resource_type') or 'resource'} {name}"
    if result.get("pass") or result.get("pass_num"):
        line += f" (pass {result.get('pass') or result.get('pass_num')})"
    dummies = (result.get("report") or {}).get("dummies") or []
    if result.get("error"):
        line += f" - {str(result['error'])[:300]}"
    elif result.get("reason"):
        line += f" - {result['reason']}"
    if dummies:
        refs = sorted({f"{d.get('token')}:{d.get('key')}" for d in dummies})
        line += f" - {len(dummies)} dummy reference(s): {', '.join(refs[:10])}"
    return line


def _append_section(lines: List[str], title: str, items: List[str]) -> None:
    """Append ``title`` and its items (capped) to ``lines``; empty sections are skipped."""
    if not items:
        return
    lines.extend(["", f"{title} ({len(items)})", "-" * (len(title) + 6)])
    lines.extend(items[:_SECTION_LINES_MAX])
    if len(items) > _SECTION_LINES_MAX:
        lines.append(f"... {len(items) - _SECTION_LINES_MAX} more")


def _notify_batch_results(body: Dict[str, Any], trigger: str) -> bool:
    """Notify on batch completion, and on any import with failures or dummies.

    Single-object S3 imports that succeeded cleanly are not notified - at
    one message per console save that would be noise nobody reads.
    """
    results = body.get("results") or []
    has_dummies = any((r.get("report") or {}).get("dummies") for r in results)
    if trigger == "s3" and not body.get("failed") and not has_dummies:
        return False
    if body.get("failed") and not body.get("imported"):
        status = "FAILED"
    elif body.get("failed"):
        status = "PARTIAL"
    else:
        status = "OK"
    source_env = os.environ.get("SOURCE_ENV", "dev01")
    target_env = os.environ.get("TARGET_ENV", "")
    subject = (
        f"[Connect Import {status}] {source_env}->{target_env}: "
        f"{body.get('imported', 0)} imported, {body.get('failed', 0)} failed"
    )
    lines = [
        f"Status:      {status}",
        f"Trigger:     {trigger}",
        f"Source env:  {source_env}",
        f"Target env:  {target_env}",
        f"Instance:    {os.environ.get('TARGET_INSTANCE_ID', '')}",
        f"Change ID:   {body.get('change_id') or '-'}",
        f"Imported:    {body.get('imported', 0)}",
        f"Failed:      {body.get('failed', 0)}",
        f"Skipped:     {body.get('skipped', 0)}",
        f"Passes:      {body.get('passes', '-')}{' (stopped early)' if body.get('stopped_early') else ''}",
    ]
    if body.get("error"):
        lines.append(f"Error:       {body['error']}")
    _append_section(lines, "Failed", [_format_result_line(r) for r in results if r.get("status") == "failed"])
    _append_section(
        lines, "Imported", [_format_result_line(r) for r in results if r.get("status") in ("created", "updated")]
    )
    _append_section(lines, "Skipped", [_format_result_line(r) for r in results if r.get("status") == "skipped"])
    by_token = ((body.get("resolution") or {}).get("dummies") or {}).get("by_token") or {}
    _append_section(
        lines, "Missing dependencies (dummies)", [f"{t}: {', '.join(keys)}" for t, keys in by_token.items()]
    )
    stubs = body.get("leftover_stubs") or []
    _append_section(
        lines, "Left as stubs", [f"{s.get('resource_type')} {s.get('resource_name')} ({s.get('id')})" for s in stubs]
    )
    return _publish_sns_notification(subject, "\n".join(lines))
