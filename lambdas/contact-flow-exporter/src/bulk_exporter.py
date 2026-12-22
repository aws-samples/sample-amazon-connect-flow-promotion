# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
bulk_exporter.py — Contact Flow Exporter

Bulk export: every contact flow / flow module / view in an instance, plus a
manifest and deletion mirroring.

Triggered by publishing a resource whose name starts with a bulk-trigger name
(``rd-flow-bulk`` / ``rd-module-bulk`` / ``rd-view-bulk``) - see
``event_router._maybe_dispatch_bulk_export``. Each resource is exported
independently: one bad flow (e.g. an unresolvable UUID in strict mode) is
recorded as a failure and never blocks the rest.

Every ``_bulk_export_all_*`` function follows the same sequence, and is long
by necessity: paginate with retry → skip bulk-trigger placeholders → apply
substitution (flows + modules: full engine; views:
``substitute_view_template_data_table_ids`` then the registry pass) → write
S3 → push Git → push manifest → ``_maybe_mirror_deletions``.

Responsibilities:
  - _collect_unique_flows      : list flows of all 10 types, de-duplicated by ID
  - _export_single_flow        : export one listed resource, never raises
  - _bulk_export_all_flows     : export every contact flow
  - _bulk_export_all_modules   : export every ACTIVE flow module
  - _bulk_export_all_views     : export every customer-managed view
"""

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

from botocore.exceptions import ClientError

from bitbucket_publisher import push_manifest_to_bitbucket
from codecommit_publisher import push_manifest_to_codecommit
from data_table_resolver import _clear_resolver_cache, _get_resource_resolvers
from event_router import _is_export_excluded, _maybe_mirror_deletions
from flow_exporter import GitPublishError, export_resource
from resource_resolvers import UnresolvedResourceError
from connect_api_client import (
    _list_contact_flow_modules_paginated_with_retry,
    _list_contact_flows_paginated_with_retry,
    _list_views_paginated_with_retry,
)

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
    need data fixes, Connect API errors need retries or IAM, anything else is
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


def _bulk_export_all_flows(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = ""
) -> Dict[str, Any]:
    """Export every contact flow (all 10 types), push the manifest, mirror deletions.

    The resolver cache is cleared first: the bulk run is the authoritative
    snapshot of the instance, so names must be fresh. The flow listing is fed
    back into the resolver so flow ARNs inside other flows resolve without a
    second ListContactFlows sweep.
    """
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_name = os.environ["INFRA_ENV"]
    _clear_resolver_cache()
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
    logger.info(
        "Bulk flow export: %s listed, %s exportable, skipped %s (trigger=%s)",
        len(listed),
        len(exportable),
        skip_reasons,
        trigger_name,
    )

    results = [
        _export_single_flow(connect_client, f, "contact_flow", instance_id, event_name, timestamp) for f in exportable
    ]
    succeeded = [r for r in results if r.get("success")]
    failed = [r for r in results if not r.get("success")]
    by_type: Dict[str, int] = {}
    for result in succeeded:
        flow_type = result["payload"].get("contact_flow_type") or "CONTACT_FLOW"
        by_type[flow_type] = by_type.get(flow_type, 0) + 1

    manifest = _push_manifests(
        [
            {
                "resource_type": "contact_flow",
                "resource_name": r["resource_name"],
                "resource_id": r["resource_id"],
                "type": r["payload"].get("contact_flow_type"),
                "s3_key": r["s3_key"],
                "content_source": r.get("content_source"),
                "arn_substitutions": r["arn_substitutions"],
            }
            for r in succeeded
        ],
        env_name,
        instance_id,
        timestamp,
    )
    # Keep EVERY flow that still exists (failed exports included) so a transient
    # export failure never deletes a valid file from Git.
    _maybe_mirror_deletions("contact_flow", [f["name"] for f in exportable], env_name, instance_id, timestamp)

    if failed:
        logger.error(
            "Bulk flow export finished with %s failure(s): %s", len(failed), [f.get("resource_name") for f in failed]
        )
    duration = round(time.monotonic() - started, 1)
    logger.info(
        "Bulk flow export done in %ss: %s exported %s, %s failed, git pushed %s",
        duration,
        len(succeeded),
        by_type,
        len(failed),
        sum(1 for r in succeeded if r["git"].get("success")),
    )
    return {
        "success": not failed,
        "bulk": True,
        "resource_type": "contact_flow",
        "exported_at": timestamp,
        "trigger_name": trigger_name,
        "listed": len(listed),
        "exported": len(succeeded),
        "failed": len(failed),
        "skipped": sum(skip_reasons.values()),
        "skip_reasons": skip_reasons,
        "exported_by_type": by_type,
        "duration_seconds": duration,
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
        "git": {"pushed": sum(1 for r in succeeded if r["git"].get("success")), "manifest": manifest},
    }


def _bulk_export_all_modules(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = ""
) -> Dict[str, Any]:
    """Export every ACTIVE flow module, push the manifest, mirror deletions.

    Only ACTIVE modules are listed - archived modules cannot be invoked and
    are not content worth promoting. Each module's Settings travel in the
    payload; the manifest records whether a module has them so a reviewer can
    spot a module whose interface schema went missing.
    """
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_name = os.environ["INFRA_ENV"]
    _clear_resolver_cache()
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
    logger.info(
        "Bulk module export: %s listed, %s exportable, skipped %s (trigger=%s)",
        len(listed),
        len(exportable),
        skip_reasons,
        trigger_name,
    )

    results = [
        _export_single_flow(connect_client, m, "contact_flow_module", instance_id, event_name, timestamp)
        for m in exportable
    ]
    succeeded = [r for r in results if r.get("success")]
    failed = [r for r in results if not r.get("success")]
    without_settings = [r["resource_name"] for r in succeeded if not r["payload"].get("module_settings")]
    if without_settings:
        logger.info("%s module(s) exported without Settings: %s", len(without_settings), without_settings)

    manifest = _push_manifests(
        [
            {
                "resource_type": "contact_flow_module",
                "resource_name": r["resource_name"],
                "resource_id": r["resource_id"],
                "type": "CONTACT_FLOW_MODULE",
                "s3_key": r["s3_key"],
                "has_settings": bool(r["payload"].get("module_settings")),
                "external_invocation": bool(
                    (r["payload"].get("external_invocation_configuration") or {}).get("Enabled")
                ),
                "arn_substitutions": r["arn_substitutions"],
            }
            for r in succeeded
        ],
        env_name,
        instance_id,
        timestamp,
    )
    _maybe_mirror_deletions("contact_flow_module", [m["name"] for m in exportable], env_name, instance_id, timestamp)

    if failed:
        logger.error(
            "Bulk module export finished with %s failure(s): %s", len(failed), [f.get("resource_name") for f in failed]
        )
    duration = round(time.monotonic() - started, 1)
    logger.info("Bulk module export done in %ss: %s exported, %s failed", duration, len(succeeded), len(failed))
    return {
        "success": not failed,
        "bulk": True,
        "resource_type": "contact_flow_module",
        "exported_at": timestamp,
        "trigger_name": trigger_name,
        "listed": len(listed),
        "exported": len(succeeded),
        "failed": len(failed),
        "skipped": sum(skip_reasons.values()),
        "skip_reasons": skip_reasons,
        "duration_seconds": duration,
        "modules_without_settings": without_settings,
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
        "git": {"pushed": sum(1 for r in succeeded if r["git"].get("success")), "manifest": manifest},
    }


def _bulk_export_all_views(
    connect_client: Any, instance_id: str, event_name: str = "BulkExport", trigger_name: str = ""
) -> Dict[str, Any]:
    """Export every customer-managed view, push the manifest, mirror deletions.

    AWS-managed views are referenced by flows but owned by AWS (identical in
    every instance), so only ``CUSTOMER_MANAGED`` views are exported. Views get
    ``substitute_view_template_data_table_ids`` before the registry pass
    (inside ``flow_exporter._apply_substitutions``) because their Template
    bodies are free-form.
    """
    started = time.monotonic()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    env_name = os.environ["INFRA_ENV"]
    _clear_resolver_cache()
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
    logger.info(
        "Bulk view export: %s listed, %s exportable, skipped %s (trigger=%s)",
        len(listed),
        len(exportable),
        skip_reasons,
        trigger_name,
    )

    results = [_export_single_flow(connect_client, v, "view", instance_id, event_name, timestamp) for v in exportable]
    succeeded = [r for r in results if r.get("success")]
    failed = [r for r in results if not r.get("success")]
    drafts = [v["name"] for v in exportable if str(v.get("state") or "").upper() == "SAVED"]
    if drafts:
        logger.info("%s view(s) exported in SAVED (unpublished) state: %s", len(drafts), drafts)

    manifest = _push_manifests(
        [
            {
                "resource_type": "view",
                "resource_name": r["resource_name"],
                "resource_id": r["resource_id"],
                "type": "VIEW",
                "s3_key": r["s3_key"],
                "arn_substitutions": r["arn_substitutions"],
            }
            for r in succeeded
        ],
        env_name,
        instance_id,
        timestamp,
    )
    _maybe_mirror_deletions("view", [v["name"] for v in exportable], env_name, instance_id, timestamp)

    if failed:
        logger.error(
            "Bulk view export finished with %s failure(s): %s", len(failed), [f.get("resource_name") for f in failed]
        )
    duration = round(time.monotonic() - started, 1)
    logger.info("Bulk view export done in %ss: %s exported, %s failed", duration, len(succeeded), len(failed))
    return {
        "success": not failed,
        "bulk": True,
        "resource_type": "view",
        "exported_at": timestamp,
        "trigger_name": trigger_name,
        "listed": len(listed),
        "exported": len(succeeded),
        "failed": len(failed),
        "skipped": sum(skip_reasons.values()),
        "skip_reasons": skip_reasons,
        "duration_seconds": duration,
        "unpublished_views": drafts,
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
        "git": {"pushed": sum(1 for r in succeeded if r["git"].get("success")), "manifest": manifest},
    }
