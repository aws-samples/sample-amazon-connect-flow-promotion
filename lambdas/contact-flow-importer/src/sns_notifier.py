# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
SNS Notifier for Contact Flow Importer

Result notifications for import runs. Notifications are best-effort: a failed
publish is logged and never changes the import outcome (the import has
already happened by then). Messages are plain text built from sections so
they read well in email and chat subscriptions; ``SNS_NOTIFICATION_TOPIC_ARN``
unset disables SNS entirely.

Plan runs (``mode=plan``) never notify: they change nothing, and the
pipeline shows the plan to the approver itself.

Responsibilities:
  - _get_sns_client           : lazy SNS client (module singleton)
  - _publish_sns_notification : publish one message (size-trimmed, never raises)
  - _notify_batch_results     : batch completion / failures / rollback / release / dummy references
  - _run_status               : OK | PARTIAL | FAILED | ROLLED BACK for the subject line
  - _format_result_line       : one line per resource result
  - _format_release_line      : one line per release alias row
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

    The detail is the error for failures, the number of dummy references
    for imports that used them, and what a rollback did to the resource -
    the things an operator acts on.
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
    if result.get("rolled_back_from"):
        line += f" - {result['rolled_back_from']} then restored"
    if result.get("rollback_error"):
        line += f" - restore failed: {str(result['rollback_error'])[:300]}"
    if result.get("note"):
        line += f" - {result['note']}"
    if dummies:
        refs = sorted({f"{d.get('token')}:{d.get('key')}" for d in dummies})
        line += f" - {len(dummies)} dummy reference(s): {', '.join(refs[:10])}"
    return line


def _format_release_line(row: Dict[str, Any]) -> str:
    """``[RELEASED] type name -> version N`` for one ``publish_release`` row."""
    status = str(row.get("status") or "unknown").upper()
    line = f"[{status}] {row.get('resource_type') or 'resource'} {row.get('resource_name') or '?'}"
    if row.get("version") is not None:
        line += f" -> version {row['version']}"
    if row.get("error"):
        line += f" - {str(row['error'])[:300]}"
    return line


def _append_section(lines: List[str], title: str, items: List[str]) -> None:
    """Append ``title`` and its items (capped) to ``lines``; empty sections are skipped."""
    if not items:
        return
    lines.extend(["", f"{title} ({len(items)})", "-" * (len(title) + 6)])
    lines.extend(items[:_SECTION_LINES_MAX])
    if len(items) > _SECTION_LINES_MAX:
        lines.append(f"... {len(items) - _SECTION_LINES_MAX} more")


def _run_status(body: Dict[str, Any]) -> str:
    """Subject status: a rollback outranks everything, then total failure, then any gap."""
    release_failed = any(r.get("status") == "release_failed" for r in body.get("release") or [])
    if body.get("rollback"):
        return "ROLLED BACK"
    if body.get("failed") and not (body.get("imported") or body.get("unchanged")):
        return "FAILED"
    if body.get("failed") or body.get("skipped") or release_failed:
        return "PARTIAL"
    return "OK"


def _notify_batch_results(body: Dict[str, Any], trigger: str) -> bool:
    """Notify on batch completion, and on any import with failures, dummies or a failed release.

    Single-object S3 imports that succeeded cleanly are not notified - at
    one message per console save that would be noise nobody reads. Plans
    are never notified.
    """
    if body.get("mode") == "plan":
        return False
    results = body.get("results") or []
    release = body.get("release") or []
    has_dummies = any((r.get("report") or {}).get("dummies") for r in results)
    release_failed = any(r.get("status") == "release_failed" for r in release)
    if trigger == "s3" and not body.get("failed") and not has_dummies and not release_failed:
        return False
    status = _run_status(body)
    source_env = os.environ.get("SOURCE_ENV", "dev01")
    target_env = os.environ.get("TARGET_ENV", "")
    subject = (
        f"[Connect Import {status}] {source_env}->{target_env}: "
        f"{body.get('imported', 0)} imported, {body.get('unchanged', 0)} unchanged, {body.get('failed', 0)} failed"
    )
    if body.get("rolled_back"):
        subject += f", {body['rolled_back']} rolled back"
    lines = [
        f"Status:      {status}",
        f"Trigger:     {trigger}",
        f"Mode:        {body.get('mode') or 'apply'}",
        f"Source env:  {source_env}",
        f"Target env:  {target_env}",
        f"Instance:    {os.environ.get('TARGET_INSTANCE_ID', '')}",
        f"Change ID:   {body.get('change_id') or '-'}",
        f"Imported:    {body.get('imported', 0)}",
        f"Unchanged:   {body.get('unchanged', 0)}",
        f"Failed:      {body.get('failed', 0)}",
        f"Skipped:     {body.get('skipped', 0)}",
        f"Rolled back: {body.get('rolled_back', 0)}",
        f"Passes:      {body.get('passes', '-')}{' (stopped early)' if body.get('stopped_early') else ''}",
    ]
    preflight = body.get("preflight")
    if preflight is not None:
        lines.append(f"Preflight:   {'passed' if preflight.get('passed') else 'FAILED - nothing was changed'}")
    if body.get("rollback"):
        restored = sum(1 for r in body.get("rollback_results") or [] if r.get("status") == "restored")
        lines.append(f"Rollback:    ran - {restored} resource(s) restored")
    if body.get("release") is not None:
        released = sum(1 for r in release if r.get("status") == "released")
        lines.append(
            f"Release:     {os.environ.get('RELEASE_ALIAS_NAME', '').strip() or '-'} - "
            f"{'FAILED, aliases moved back' if release_failed else f'{released} alias(es) moved'}"
        )
    if body.get("time_budget_exhausted"):
        lines.append("Time budget: exhausted - pending resources were not processed")
    if body.get("error"):
        lines.append(f"Error:       {body['error']}")
    _append_section(lines, "Failed", [_format_result_line(r) for r in results if r.get("status") == "failed"])
    _append_section(
        lines, "Rolled back", [_format_result_line(r) for r in results if r.get("status") == "rolled_back"]
    )
    _append_section(
        lines,
        "Restore failed",
        [
            f"{r.get('resource_type')} {r.get('resource_name')} ({r.get('id')}) - {r.get('error') or r.get('status')}"
            for r in body.get("rollback_results") or []
            if r.get("status") != "restored"
        ],
    )
    _append_section(
        lines, "Imported", [_format_result_line(r) for r in results if r.get("status") in ("created", "updated")]
    )
    _append_section(lines, "Unchanged", [_format_result_line(r) for r in results if r.get("status") == "unchanged"])
    _append_section(lines, "Skipped", [_format_result_line(r) for r in results if r.get("status") == "skipped"])
    _append_section(lines, "Release", [_format_release_line(r) for r in release])
    _append_section(
        lines,
        "Preflight unresolved references",
        sorted(
            {
                f"{u.get('resource_name')}: {u.get('token', 'placeholder')}:{u.get('key', u.get('placeholder'))}"
                for u in (preflight or {}).get("unresolved") or []
            }
        ),
    )
    by_token = ((body.get("resolution") or {}).get("dummies") or {}).get("by_token") or {}
    _append_section(
        lines, "Missing dependencies (dummies)", [f"{t}: {', '.join(keys)}" for t, keys in by_token.items()]
    )
    stubs = body.get("leftover_stubs") or []
    _append_section(
        lines, "Left as stubs", [f"{s.get('resource_type')} {s.get('resource_name')} ({s.get('id')})" for s in stubs]
    )
    return _publish_sns_notification(subject, "\n".join(lines))
