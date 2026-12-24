# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
bulk_exporter.py — Contact Flow Exporter

Bulk export: every contact flow / flow module / view in an instance, plus a
manifest and deletion mirroring.

Two entry points:

* publishing a resource whose name starts with a bulk-trigger name
  (``rd-flow-bulk`` / ``rd-module-bulk`` / ``rd-view-bulk``) exports one type -
  see ``event_router._maybe_dispatch_bulk_export``;
* a direct invoke ``{"action": "bulk_export", "resource_types": [...]}``
  (default: all three types, modules first) - see ``run_bulk_export``. The
  reconciliation schedule uses it.

Each resource is exported independently: one bad flow (e.g. an unresolvable
UUID in strict mode, or a failed Git push) is recorded as a failure and never
blocks the rest.

A bulk run watches the Lambda deadline. Before each resource it compares the
remaining time with a reserve (``_DEADLINE_RESERVE_MS`` plus twice the
slowest export so far); when the deadline is near it stops cleanly, returns
``incomplete: true`` and - with ``BULK_EXPORT_CONTINUATION`` (default on) -
re-invokes the function asynchronously with a continuation payload that
resumes after the last processed resource. A type's manifest and its
deletion mirroring run only in the invocation that finishes the type's whole
inventory: an interrupted pass proves nothing about which Git files are stale.

Per type the sequence is: list with retry → skip bulk-trigger placeholders →
export each resource through ``flow_exporter`` (substitution, S3, Git) →
push the manifest → ``_maybe_mirror_deletions``.

Environment variables (besides the handler's):
  BULK_EXPORT_CONTINUATION : ``true``/``false`` (default ``true``) - re-invoke to finish an incomplete run
  AWS_LAMBDA_FUNCTION_NAME : set by Lambda; the function that is re-invoked

Responsibilities:
  - run_bulk_export          : export several types in order, deadline-aware, with continuation
  - parse_continuation       : validate a continuation payload (it arrives through an invoke)
  - _Deadline                : remaining-time tracker for the Lambda context
  - _bulk_export_type        : one type: inventory, resumable export loop, manifest, mirroring
  - _flow_inventory / _module_inventory / _view_inventory : listing + skip classification per type
  - _manifest_entry          : manifest row for one exported resource
  - _send_continuation       : asynchronous self-invoke with the continuation payload
  - _push_manifests          : manifest to every configured Git target
  - _collect_unique_flows    : list flows of all 10 types, de-duplicated by ID
  - _export_single_flow      : export one listed resource, never raises
  - _bulk_export_all_flows / _bulk_export_all_modules / _bulk_export_all_views : one-type runs
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import boto3
from botocore.exceptions import ClientError

from bitbucket_publisher import push_manifest_to_bitbucket
from codecommit_publisher import push_manifest_to_codecommit
from connect_api_client import (
    _list_contact_flow_modules_paginated_with_retry,
    _list_contact_flows_paginated_with_retry,
    _list_views_paginated_with_retry,
)
from connect_template import PROMOTABLE_TYPES, STATUS_SAVED, name_match_key
from data_table_resolver import _clear_resolver_cache, _get_resource_resolvers
from event_router import _is_export_excluded, _maybe_mirror_deletions
from flow_exporter import GitPublishError, _publish_failed, export_resource
from resource_resolvers import UnresolvedResourceError
from retry_utils import retry_operation

logger = logging.getLogger(__name__)

#: Every ContactFlowType - ListContactFlows returns only CONTACT_FLOW otherwise.
_ALL_FLOW_TYPES: List[str] = [
    "CONTACT_FLOW",
    "CUSTOMER_QUEUE",
    "CUSTOMER_HOLD",
    "CUSTOMER_WHISPER",
    "AGENT_HOLD",
    "AGENT_WHISPER",
    "OUTBOUND_WHISPER",
    "AGENT_TRANSFER",
    "QUEUE_TRANSFER",
    "CAMPAIGN",
]

#: Error codes meaning "this ContactFlowType is not available in this instance"
#: (e.g. CAMPAIGN before outbound campaigns are enabled) - skip the type, don't fail.
_UNSUPPORTED_TYPE_CODES = ("InvalidParameterException", "ValidationException", "InvalidRequestException")
_PAGE_SIZE = 100
_FALSEY = ("false", "0", "no", "off")

#: Time kept free at the end of an invocation for the manifest, deletion
#: mirroring (each a Git push per target) and the continuation invoke.
_DEADLINE_RESERVE_MS = 45_000
#: Upper bound of chained invocations for one bulk run; each round must make
#: progress, so this only stops a run that keeps failing to finish.
_MAX_CONTINUATION_ROUNDS = 50
#: Asynchronous invoke payloads are limited to 256 KB; stay well below it.
_MAX_CONTINUATION_BYTES = 200_000
_MAX_CARRIED_ENTRIES = 20_000
_MAX_NAME_CHARS = 512

#: Manifest row fields a continuation may carry forward.
_MANIFEST_FIELDS = frozenset(
    {
        "resource_type",
        "resource_name",
        "resource_id",
        "type",
        "status",
        "s3_key",
        "content_source",
        "has_settings",
        "external_invocation",
        "arn_substitutions",
    }
)

_LAMBDA_CLIENT: Optional[Any] = None


class _Deadline:
    """Remaining-time tracker for one invocation; never near without a Lambda context (tests, local runs)."""

    def __init__(self, context: Any) -> None:
        getter = getattr(context, "get_remaining_time_in_millis", None)
        self._remaining = getter if callable(getter) else None
        self._slowest_ms = 0
        #: Resources processed and types finished in this invocation.
        self.progress = 0

    def record(self, duration_ms: Any) -> None:
        """Account for one processed resource (its duration sizes the reserve)."""
        self._slowest_ms = max(self._slowest_ms, int(duration_ms or 0))
        self.progress += 1

    def near(self) -> bool:
        """True when the next resource might not finish before the reserve is reached."""
        if self._remaining is None:
            return False
        try:
            remaining = int(self._remaining())
        except Exception:  # noqa: BLE001 - a broken context must not stop an export
            return False
        return remaining < _DEADLINE_RESERVE_MS + 2 * self._slowest_ms


def _push_manifests(
    entries: List[Dict[str, Any]], env_name: str, instance_id: str, timestamp: str
) -> Dict[str, Any]:
    """Write the bulk manifest to every configured Git target; never raises.

    Returns the Bitbucket result (the shape callers have always received) with
    the CodeCommit outcome attached under ``codecommit``. Either target may be
    disabled; neither can fail the export.
    """
    manifest = push_manifest_to_bitbucket(entries, env_name, instance_id, timestamp)
    codecommit = push_manifest_to_codecommit(entries, env_name, instance_id, timestamp)
    if codecommit.get("success"):
        logger.info("CodeCommit manifest: changed=%s commit=%s", codecommit.get("changed"), codecommit.get("commit"))
    elif not codecommit.get("skipped"):
        logger.warning("CodeCommit manifest push failed: %s", codecommit.get("error"))
    return {**manifest, "codecommit": codecommit} if isinstance(manifest, dict) else manifest


def _collect_unique_flows(connect_client: Any, instance_id: str) -> List[Dict[str, Any]]:
    """List flows type-by-type across all 10 ContactFlowTypes, de-duplicated by ID.

    Listing per type (rather than one call with all types) isolates a type the
    instance rejects - CAMPAIGN is refused by instances without outbound
    campaigns - so one unsupported type never hides every other flow. A flow
    can also be returned under more than one type filter; without
    de-duplication it would be exported (and committed) twice and the
    manifest would double-count it.
    """
    seen: Dict[str, Dict[str, Any]] = {}
    duplicates = 0
    skipped_types: List[str] = []
    per_type: Dict[str, int] = {}
    for flow_type in _ALL_FLOW_TYPES:
        try:
            summaries = _list_contact_flows_paginated_with_retry(connect_client, instance_id, [flow_type])
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in _UNSUPPORTED_TYPE_CODES:
                logger.warning(
                    "ContactFlowType %s not listable in %s (%s); skipping type", flow_type, instance_id, code
                )
                skipped_types.append(flow_type)
                continue
            raise
        for item in summaries:
            flow_id = item.get("Id")
            if not flow_id:
                continue
            if flow_id in seen:
                duplicates += 1
                continue
            per_type[flow_type] = per_type.get(flow_type, 0) + 1
            seen[flow_id] = {
                "id": flow_id,
                "name": item.get("Name"),
                "type": item.get("ContactFlowType"),
                "state": item.get("ContactFlowState"),
                "status": item.get("ContactFlowStatus"),
            }
        logger.debug("Listed %s %s flow(s)", per_type.get(flow_type, 0), flow_type)
    if duplicates:
        logger.info("De-duplicated %s flow(s) returned under more than one type", duplicates)
    logger.info(
        "Collected %s unique flow(s) in %s by type %s (skipped types: %s)",
        len(seen),
        instance_id,
        per_type,
        skipped_types or "none",
    )
    return sorted(seen.values(), key=lambda f: (f.get("name") or "").lower())


def _export_single_flow(
    connect_client: Any, summary: Dict[str, Any], resource_type: str, instance_id: str, event_name: str, timestamp: str
) -> Dict[str, Any]:
    """Export one listed resource (any type) through ``flow_exporter``; never raises.

    Despite the historical name this handles flows, modules and views - the
    pipeline is identical. Failures are classified so the bulk summary can
    say *why* a resource was not exported: strict-mode unresolved references
    need data fixes, Connect API errors need retries or IAM, a failed Git
    push needs the Git target fixed (its S3 export exists), anything else is
    a bug worth a stack trace.
    """
    started = time.monotonic()
    try:
        result = export_resource(
            event_name, resource_type, instance_id, summary["id"], connect_client=connect_client, timestamp=timestamp
        )
        result["duration_ms"] = int((time.monotonic() - started) * 1000)
        return result
    except GitPublishError as exc:
        # The S3 object exists; the failure is recorded (not raised) so one Git
        # outage does not stop the bulk run, and the resource is kept for mirroring.
        logger.error("Bulk export of %s %s: %s", resource_type, summary.get("name"), exc)
        return {
            "success": False,
            "resource_type": resource_type,
            "resource_id": summary.get("id"),
            "resource_name": summary.get("name"),
            "error": str(exc),
            "error_type": "git_publish",
            "s3_key": exc.result.get("s3_key"),
            "git_publish_failures": exc.failures,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except UnresolvedResourceError as exc:
        logger.error("Bulk export of %s %s blocked by strict mode: %s", resource_type, summary.get("name"), exc)
        error_type, error = "unresolved_resource", str(exc)
    except ClientError as exc:
        error_type = exc.response.get("Error", {}).get("Code", "ClientError")
        error = str(exc)
        if error_type == "ResourceNotFoundException":
            logger.warning("%s %s disappeared between listing and export", resource_type, summary.get("name"))
        else:
            logger.error("Bulk export of %s %s failed (%s): %s", resource_type, summary.get("name"), error_type, exc)
    except Exception as exc:  # noqa: BLE001 - one failure must not stop the bulk run
        error_type, error = type(exc).__name__, str(exc)
        logger.error("Bulk export of %s %s failed: %s", resource_type, summary.get("name"), exc, exc_info=True)
    return {
        "success": False,
        "resource_type": resource_type,
        "resource_id": summary.get("id"),
        "resource_name": summary.get("name"),
        "error": error,
        "error_type": error_type,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


# ==========================================================================
# Inventories: (listed, exportable, skip_reasons) per resource type
# ==========================================================================
Inventory = Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]


def _flow_inventory(connect_client: Any, instance_id: str) -> Inventory:
    """Every contact flow (all 10 types); bulk triggers, ARCHIVED and unnamed flows are skipped.

    The listing is fed back into the resolver so flow ARNs inside other flows
    resolve without a second ListContactFlows sweep.
    """
    listed = _collect_unique_flows(connect_client, instance_id)
    _get_resource_resolvers(instance_id).prime(
        "contact_flow", {f["id"]: f["name"] for f in listed if f.get("id") and f.get("name")}
    )
    skip_reasons: Dict[str, int] = {"bulk_trigger": 0, "archived": 0, "unnamed": 0}
    exportable: List[Dict[str, Any]] = []
    for flow in listed:
        if not flow.get("name"):
            skip_reasons["unnamed"] += 1
        elif _is_export_excluded(flow["name"]):
            skip_reasons["bulk_trigger"] += 1
        elif str(flow.get("state") or "").upper() == "ARCHIVED":
            skip_reasons["archived"] += 1
        else:
            exportable.append(flow)
    return listed, exportable, skip_reasons


def _module_inventory(connect_client: Any, instance_id: str) -> Inventory:
    """Every ACTIVE flow module - archived modules cannot be invoked and are not worth promoting."""
    listed: List[Dict[str, Any]] = [
        {"id": m.get("Id"), "name": m.get("Name"), "state": m.get("State")}
        for m in _list_contact_flow_modules_paginated_with_retry(connect_client, instance_id, "ACTIVE")
        if m.get("Id")
    ]
    logger.debug("Listed %s ACTIVE module(s)", len(listed))
    _get_resource_resolvers(instance_id).prime(
        "contact_flow_module", {m["id"]: m["name"] for m in listed if m.get("name")}
    )
    skip_reasons: Dict[str, int] = {"bulk_trigger": 0, "inactive": 0, "unnamed": 0}
    exportable: List[Dict[str, Any]] = []
    for module in listed:
        if not module.get("name"):
            skip_reasons["unnamed"] += 1
        elif _is_export_excluded(module["name"]):
            skip_reasons["bulk_trigger"] += 1
        elif str(module.get("state") or "ACTIVE").upper() != "ACTIVE":
            skip_reasons["inactive"] += 1
        else:
            exportable.append(module)
    return listed, exportable, skip_reasons


def _view_inventory(connect_client: Any, instance_id: str) -> Inventory:
    """Every customer-managed view.

    AWS-managed views are referenced by flows but owned by AWS (identical in
    every instance), so only ``CUSTOMER_MANAGED`` views are exported. Views get
    ``substitute_view_template_data_table_ids`` before the registry pass
    (inside ``flow_exporter._apply_substitutions``) because their Template
    bodies are free-form.
    """
    listed: List[Dict[str, Any]] = [
        {"id": v.get("Id"), "name": v.get("Name"), "state": v.get("Status")}
        for v in _list_views_paginated_with_retry(connect_client, instance_id, "CUSTOMER_MANAGED")
        if v.get("Id")
    ]
    logger.debug("Listed %s customer-managed view(s)", len(listed))
    _get_resource_resolvers(instance_id).prime("view", {v["id"]: v["name"] for v in listed if v.get("name")})
    skip_reasons: Dict[str, int] = {"bulk_trigger": 0, "unnamed": 0}
    exportable: List[Dict[str, Any]] = []
    for view in listed:
        if not view.get("name"):
            skip_reasons["unnamed"] += 1
        elif _is_export_excluded(view["name"]):
            skip_reasons["bulk_trigger"] += 1
        else:
            exportable.append(view)
    return listed, exportable, skip_reasons


_INVENTORIES: Dict[str, Callable[[Any, str], Inventory]] = {
    "contact_flow": _flow_inventory,
    "contact_flow_module": _module_inventory,
    "view": _view_inventory,
}


def _manifest_entry(resource_type: str, result: Dict[str, Any]) -> Dict[str, Any]:
    """Manifest row for one exported resource (the shape both Git publishers merge per type)."""
    payload = result["payload"]
    entry: Dict[str, Any] = {
        "resource_type": resource_type,
        "resource_name": result["resource_name"],
        "resource_id": result["resource_id"],
        "type": payload.get("contact_flow_type"),
        "status": payload.get("status"),
        "s3_key": result["s3_key"],
    }
    if resource_type == "contact_flow":
        entry["content_source"] = result.get("content_source")
    elif resource_type == "contact_flow_module":
        entry["has_settings"] = bool(payload.get("module_settings"))
        entry["external_invocation"] = bool((payload.get("external_invocation_configuration") or {}).get("Enabled"))
    entry["arn_substitutions"] = result["arn_substitutions"]
    return entry


def _sort_key(item: Dict[str, Any]) -> Tuple[str, str, str]:
    """Deterministic export order (and continuation cursor): name as the importer compares it, then name, ID."""
    return name_match_key(item.get("name")), str(item.get("name") or ""), str(item.get("id") or "")


def _git_failures(result: Dict[str, Any]) -> int:
    """Failed Git targets in a manifest result (Bitbucket result with ``codecommit`` attached)."""
    if not isinstance(result, dict):
        return 0
    return int(_publish_failed(result)) + int(_publish_failed(result.get("codecommit")))


# ==========================================================================
# One type
# ==========================================================================
def _bulk_export_type(
    resource_type: str,
    connect_client: Any,
    instance_id: str,
    event_name: str,
    trigger_name: str,
    deadline: _Deadline,
    start_after: Optional[Dict[str, str]] = None,
    carried_entries: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], Optional[List[Dict[str, Any]]]]:
    """Export one type (resuming after ``start_after``); returns ``(summary, manifest_entries)``.

    The resolver cache is cleared first: the bulk run is the authoritative
    snapshot of the instance, so names must be fresh. The manifest and the
    deletion mirroring run only when this invocation reaches the end of the
    type's inventory. ``carried_entries`` are the manifest rows of earlier
    rounds of the same run; None means they were too large to carry, and the
    manifest is then left as it is (it is informational) while mirroring
    still runs - it depends only on the fresh listing. The kept list for
    mirroring holds EVERY exportable resource, failed exports included, so a
    transient export failure never deletes a valid file from Git.
    """
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_name = os.environ["INFRA_ENV"]
    _clear_resolver_cache()
    listed, exportable, skip_reasons = _INVENTORIES[resource_type](connect_client, instance_id)
    exportable.sort(key=_sort_key)
    cursor = _sort_key(start_after) if start_after else None
    todo = [item for item in exportable if cursor is None or _sort_key(item) > cursor]
    logger.info(
        "Bulk %s export: %s listed, %s exportable, %s to do%s, skipped %s (trigger=%s)",
        resource_type,
        len(listed),
        len(exportable),
        len(todo),
        f" (resuming after {start_after.get('name')!r})" if start_after else "",
        skip_reasons,
        trigger_name,
    )

    results: List[Dict[str, Any]] = []
    for item in todo:
        if deadline.progress and deadline.near():
            break
        result = _export_single_flow(connect_client, item, resource_type, instance_id, event_name, timestamp)
        deadline.record(result.get("duration_ms"))
        results.append(result)
    complete = len(results) == len(todo)
    last = todo[len(results) - 1] if results else None
    succeeded = [r for r in results if r.get("success")]
    failed = [r for r in results if not r.get("success")]
    entries: Optional[List[Dict[str, Any]]] = None
    if carried_entries is not None:
        entries = list(carried_entries) + [_manifest_entry(resource_type, r) for r in succeeded]

    mirror_failures = 0
    if not complete:
        manifest: Dict[str, Any] = {"success": False, "skipped": True, "reason": "incomplete"}
        logger.warning(
            "Bulk %s export stopped before the Lambda deadline after %s of %s resource(s); "
            "manifest and deletion mirroring wait for the end of the inventory",
            resource_type,
            len(results),
            len(todo),
        )
    else:
        deadline.progress += 1
        if entries is None:
            manifest = {"success": False, "skipped": True, "reason": "manifest_rows_not_carried"}
            logger.warning("Manifest for %s not updated: earlier rounds' rows were too large to carry", resource_type)
        else:
            manifest = _push_manifests(entries, env_name, instance_id, timestamp)
        kept = [item["name"] for item in exportable]
        mirror_failures = _maybe_mirror_deletions(resource_type, kept, env_name, instance_id, timestamp) or 0

    if failed:
        logger.error(
            "Bulk %s export finished with %s failure(s): %s",
            resource_type,
            len(failed),
            [f.get("resource_name") for f in failed],
        )
    duration = round(time.monotonic() - started, 1)
    pushed = sum(1 for r in succeeded if (r.get("git") or {}).get("success"))
    logger.info(
        "Bulk %s export done in %ss: %s exported, %s failed, git pushed %s, complete=%s",
        resource_type,
        duration,
        len(succeeded),
        len(failed),
        pushed,
        complete,
    )
    summary: Dict[str, Any] = {
        "success": not failed,
        "bulk": True,
        "resource_type": resource_type,
        "exported_at": timestamp,
        "trigger_name": trigger_name,
        "listed": len(listed),
        "exported": len(succeeded),
        "failed": len(failed),
        "skipped": sum(skip_reasons.values()),
        "skip_reasons": skip_reasons,
        "duration_seconds": duration,
        "incomplete": not complete,
        "remaining": len(todo) - len(results),
        "resume_after": None if complete or last is None else {"name": last["name"], "id": last["id"]},
        "failures": [
            {
                "resource_name": f.get("resource_name"),
                "resource_id": f.get("resource_id"),
                "error_type": f.get("error_type"),
                "error": f.get("error"),
            }
            for f in failed
        ],
        "exported_names": [r["resource_name"] for r in succeeded],
        "unpublished": [r["resource_name"] for r in succeeded if r.get("status") == STATUS_SAVED],
        # A failed Git publish still wrote its S3 object (the system of record).
        "s3_written": len(succeeded) + sum(1 for f in failed if f.get("s3_key")),
        "export_failures": sum(1 for f in failed if f.get("error_type") != "git_publish"),
        "git_publish_failures": sum(int(r.get("git_publish_failures") or 0) for r in results)
        + _git_failures(manifest)
        + mirror_failures,
        "git": {"pushed": pushed, "manifest": manifest, "mirror_failures": mirror_failures},
    }
    if resource_type == "contact_flow":
        by_type: Dict[str, int] = {}
        for result in succeeded:
            flow_type = result["payload"].get("contact_flow_type") or "CONTACT_FLOW"
            by_type[flow_type] = by_type.get(flow_type, 0) + 1
        summary["exported_by_type"] = by_type
    elif resource_type == "contact_flow_module":
        summary["modules_without_settings"] = [
            r["resource_name"] for r in succeeded if not r["payload"].get("module_settings")
        ]
        if summary["modules_without_settings"]:
            logger.info("Module(s) exported without Settings: %s", summary["modules_without_settings"])
    else:
        summary["unpublished_views"] = summary["unpublished"]
    if summary["unpublished"]:
        logger.info("%s(s) exported in SAVED (unpublished) state: %s", resource_type, summary["unpublished"])
    return summary, entries


# ==========================================================================
# Several types, deadline and continuation
# ==========================================================================
def _bounded_text(value: Any) -> bool:
    """True for a non-empty string of at most ``_MAX_NAME_CHARS`` characters."""
    return isinstance(value, str) and 0 < len(value) <= _MAX_NAME_CHARS


def parse_continuation(raw: Any, resource_types: Sequence[str]) -> Dict[str, Any]:
    """Validate a continuation payload; raises ``ValueError`` with the reason.

    It arrives through an invoke, so nothing is trusted: the round is bounded,
    the resumed type must be the first requested type, and carried manifest
    rows keep only known fields of that type.
    """
    if not isinstance(raw, dict):
        raise ValueError("continuation must be an object")
    round_no = raw.get("round")
    if not isinstance(round_no, int) or isinstance(round_no, bool) or not 2 <= round_no <= _MAX_CONTINUATION_ROUNDS:
        raise ValueError(f"continuation.round must be an integer between 2 and {_MAX_CONTINUATION_ROUNDS}")
    resource_type = raw.get("resource_type")
    if not resource_types or resource_type != resource_types[0]:
        raise ValueError("continuation.resource_type must be the first of resource_types")
    start_after = raw.get("start_after")
    if start_after is not None:
        if not isinstance(start_after, dict) or not all(_bounded_text(start_after.get(k)) for k in ("name", "id")):
            raise ValueError("continuation.start_after must be {name, id} strings")
        start_after = {"name": start_after["name"], "id": start_after["id"]}
    rows = raw.get("manifest_entries")
    entries: Optional[List[Dict[str, Any]]] = None
    if rows is not None:
        if not isinstance(rows, list) or len(rows) > _MAX_CARRIED_ENTRIES:
            raise ValueError("continuation.manifest_entries must be a list")
        entries = [
            {k: v for k, v in row.items() if k in _MANIFEST_FIELDS}
            for row in rows
            if isinstance(row, dict)
            and row.get("resource_type") == resource_type
            and _bounded_text(row.get("resource_name"))
        ]
    return {"round": round_no, "resource_type": resource_type, "start_after": start_after, "manifest_entries": entries}


def _lambda_client() -> Any:
    """Lazy boto3 Lambda client (only a run that needs a continuation pays for it)."""
    global _LAMBDA_CLIENT
    if _LAMBDA_CLIENT is None:
        _LAMBDA_CLIENT = boto3.client("lambda", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _LAMBDA_CLIENT


def _send_continuation(payload: Dict[str, Any], progressed: bool) -> Dict[str, Any]:
    """Re-invoke this function asynchronously to finish the run; never raises.

    Not sent when disabled, outside Lambda, at the round limit, or when this
    invocation made no progress (resending the same cursor would loop).
    Carried manifest rows are dropped when the payload would exceed the
    asynchronous invoke limit.
    """
    round_no = payload["continuation"]["round"]
    if os.environ.get("BULK_EXPORT_CONTINUATION", "true").strip().lower() in _FALSEY:
        return {"sent": False, "reason": "BULK_EXPORT_CONTINUATION is disabled"}
    if not progressed:
        logger.error("Bulk export made no progress before the deadline; not continuing (would loop)")
        return {"sent": False, "reason": "no progress in this invocation"}
    if round_no > _MAX_CONTINUATION_ROUNDS:
        logger.error("Bulk export reached %s rounds without finishing; not continuing", _MAX_CONTINUATION_ROUNDS)
        return {"sent": False, "reason": "round limit reached"}
    function_name = os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "").strip()
    if not function_name:
        return {"sent": False, "reason": "AWS_LAMBDA_FUNCTION_NAME is not set"}
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    if len(body) > _MAX_CONTINUATION_BYTES:
        logger.warning("Continuation payload is %s bytes; dropping the carried manifest rows", len(body))
        payload["continuation"]["manifest_entries"] = None
        body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    try:
        retry_operation(
            _lambda_client().invoke,
            operation_name="lambda:Invoke",
            FunctionName=function_name,
            InvocationType="Event",
            Payload=body,
        )
    except Exception as exc:  # noqa: BLE001 - reported as incomplete (and alarmed), never raised
        logger.error("Could not send the bulk export continuation (round %s): %s", round_no, exc)
        return {"sent": False, "error": str(exc)}
    logger.info(
        "Bulk export continues in round %s with %s (after %s)",
        round_no,
        payload["resource_types"],
        (payload["continuation"].get("start_after") or {}).get("name"),
    )
    return {"sent": True, "round": round_no}


def run_bulk_export(
    connect_client: Any,
    instance_id: str,
    resource_types: Optional[Sequence[str]] = None,
    context: Any = None,
    event_name: str = "BulkExport",
    trigger_name: str = "",
    continuation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Export ``resource_types`` in order (default modules, views, flows); deadline-aware.

    ``continuation`` is a payload validated by ``parse_continuation``. Each
    invocation processes at least one resource (or finishes one type), so a
    chain of continuations always moves forward. Returns the per-type
    summaries under ``results`` plus ``incomplete``, ``pending_types``, the
    ``continuation`` outcome and the run's totals of ``s3_written``,
    ``export_failures`` and ``git_publish_failures`` (the handler's metrics).
    """
    types = list(resource_types or PROMOTABLE_TYPES)
    deadline = _Deadline(context)
    round_no = continuation["round"] if continuation else 1
    results: Dict[str, Dict[str, Any]] = {}
    pending: List[str] = []
    resume: Dict[str, Any] = {}
    for index, resource_type in enumerate(types):
        if deadline.progress and deadline.near():
            pending, resume = types[index:], {"start_after": None, "manifest_entries": []}
            break
        resumed = continuation if continuation and index == 0 else None
        summary, entries = _bulk_export_type(
            resource_type,
            connect_client,
            instance_id,
            event_name,
            trigger_name,
            deadline,
            start_after=resumed["start_after"] if resumed else None,
            carried_entries=resumed["manifest_entries"] if resumed else [],
        )
        results[resource_type] = summary
        if summary["incomplete"]:
            pending, resume = types[index:], {"start_after": summary["resume_after"], "manifest_entries": entries}
            break

    sent: Optional[Dict[str, Any]] = None
    if pending:
        sent = _send_continuation(
            {
                "action": "bulk_export",
                "instance_id": instance_id,
                "resource_types": pending,
                "trigger_name": trigger_name,
                "continuation": {"round": round_no + 1, "resource_type": pending[0], **resume},
            },
            progressed=deadline.progress > 0,
        )
    summaries = list(results.values())
    return {
        "success": all(s["success"] for s in summaries),
        "bulk": True,
        "action": "bulk_export",
        "instance_id": instance_id,
        "resource_types": types,
        "round": round_no,
        "incomplete": bool(pending),
        "pending_types": pending,
        "continuation": sent,
        "exported": sum(s["exported"] for s in summaries),
        "failed": sum(s["failed"] for s in summaries),
        "s3_written": sum(s["s3_written"] for s in summaries),
        "export_failures": sum(s["export_failures"] for s in summaries),
        "git_publish_failures": sum(s["git_publish_failures"] for s in summaries),
        "results": results,
    }


def _single_type_run(
    resource_type: str, connect_client: Any, instance_id: str, event_name: str, trigger_name: str, context: Any
) -> Dict[str, Any]:
    """One-type bulk run, returned in the per-type summary shape (plus the run's outcome fields)."""
    run = run_bulk_export(connect_client, instance_id, [resource_type], context, event_name, trigger_name)
    summary = dict(run["results"][resource_type])
    summary.update({key: run[key] for key in ("round", "incomplete", "continuation")})
    return summary


def _bulk_export_all_flows(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = "", context: Any = None
) -> Dict[str, Any]:
    """Export every contact flow (all 10 types), push the manifest, mirror deletions."""
    return _single_type_run("contact_flow", connect_client, instance_id, event_name, trigger_name, context)


def _bulk_export_all_modules(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = "", context: Any = None
) -> Dict[str, Any]:
    """Export every ACTIVE flow module, push the manifest, mirror deletions."""
    return _single_type_run("contact_flow_module", connect_client, instance_id, event_name, trigger_name, context)


def _bulk_export_all_views(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = "", context: Any = None
) -> Dict[str, Any]:
    """Export every customer-managed view, push the manifest, mirror deletions."""
    return _single_type_run("view", connect_client, instance_id, event_name, trigger_name, context)
