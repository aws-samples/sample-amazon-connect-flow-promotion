# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
event_router.py — Contact Flow Exporter

Routes CloudTrail EventBridge events to the correct resource type and
detects bulk-export trigger flows.

Responsibilities:
  - determine_resource_type       : map CloudTrail eventName → (resource_type, s3_subfolder)
  - normalize_resource_id         : percent-decode / unwrap ARN / strip ':$SAVED' qualifier
  - extract_resource_ids          : extract instance ID and resource ID from event detail
  - _first                        : first non-empty string among candidates
  - _extract_contact_flow_id      : contact flow ID from request / response elements
  - _extract_module_id            : flow module ID from request / response elements
  - _extract_view_id              : view ID from request / response (CreateView nests it)
  - _is_bulk_trigger              : detect contact-flow bulk-export trigger name
  - _is_module_bulk_trigger       : detect module bulk-export trigger name
  - _is_view_bulk_trigger         : detect view bulk-export trigger name
  - _is_export_excluded           : True for ANY bulk-trigger name (never exported)
  - _maybe_dispatch_bulk_export   : run the matching bulk export for a trigger name
  - _maybe_mirror_deletions       : prune stale files from every Git target after a complete bulk export

CloudTrail records the Connect *request*, so identifiers arrive in many
shapes: plain UUIDs, full ARNs, ``<uuid>:$SAVED`` qualified IDs and - on
events relayed through another bus - percent-encoded (sometimes twice). All
are normalised to the bare resource UUID the Describe* APIs accept.

The ``_private`` helpers above are imported by ``lambda_handler`` and
``bulk_exporter``; their names and signatures are part of the module contract.
"""

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_INSTANCE_IN_ARN_RE = re.compile(r"instance/(" + _UUID_RE.pattern + r")")
_MAX_DECODE_PASSES = 3

#: CloudTrail eventNames this Lambda is subscribed to (see EventBridge rule).
SUPPORTED_EVENT_NAMES = frozenset(
    {
        "UpdateContactFlowContent",
        "CreateContactFlow",
        "PublishFlowVersion",
        "UpdateContactFlowModuleContent",
        "CreateContactFlowModule",
        "UpdateViewContent",
        "CreateView",
    }
)

#: Resource types whose Git folder deletion mirroring may prune.
_MIRRORED_TYPES = frozenset({"contact_flow", "contact_flow_module", "view"})

_DEFAULT_FLOW_TRIGGER = "rd-flow-bulk"
_DEFAULT_MODULE_TRIGGER = "rd-module-bulk"
_DEFAULT_VIEW_TRIGGER = "rd-view-bulk"


def determine_resource_type(event_name: str) -> Tuple[str, str]:
    """Map a CloudTrail ``eventName`` to ``(resource_type, s3_subfolder)``.

    ``contactflowmodule`` is tested before ``contactflow`` because the latter
    is a substring of the former; ``view`` is only a view when the name does
    not also mention contact flows.
    """
    name = (event_name or "").lower()
    if "contactflowmodule" in name:
        return "contact_flow_module", "contact-flow-modules"
    if "view" in name and "contactflow" not in name:
        return "view", "views"
    if "contactflow" in name:
        return "contact_flow", "contact-flows"
    if "rule" in name:
        return "rule", "rules"
    if "evaluationform" in name:
        return "evaluation_form", "evaluation-forms"
    return "contact_flow", "contact-flows"


def normalize_resource_id(value: Optional[str]) -> Optional[str]:
    """Reduce any CloudTrail representation of an ID to the bare resource UUID.

    Order is significant:
    1. percent-decode (up to 3x - relayed events double-encode ``%253A``);
    2. unwrap an ARN to its last path segment - an ARN holds TWO UUIDs
       (instance + resource) and a naive search would return the instance;
    3. regex-extract the UUID, which also drops ``:$SAVED``/``:$LATEST``/``:<n>``
       qualifiers that Describe* rejects with InvalidRequestException;
    4. otherwise return the pre-qualifier text (never None - an empty result
       hides the offending ID from the logs).
    """
    if value is None:
        return None
    text = str(value).strip()
    for _ in range(_MAX_DECODE_PASSES):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    if text.startswith("arn:") and "/" in text:
        text = text.rsplit("/", 1)[-1]
    match = _UUID_RE.search(text)
    if match:
        return match.group(0)
    return text.split(":", 1)[0]


def extract_resource_ids(detail: Dict[str, Any], resource_type: str) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(instance_id, resource_id)`` from a CloudTrail event ``detail``.

    The instance ID comes from ``instanceId`` when present, otherwise from any
    ARN in the request/response (Create* responses carry only the ARN).
    """
    req = detail.get("requestParameters") or {}
    resp = detail.get("responseElements") or {}
    if not isinstance(req, dict):
        req = {}
    if not isinstance(resp, dict):
        resp = {}

    raw_instance = _first(req.get("instanceId"), req.get("InstanceId"), resp.get("instanceId"))
    instance_id: Optional[str] = None
    if raw_instance:
        decoded = unquote(unquote(raw_instance))
        in_arn = _INSTANCE_IN_ARN_RE.search(decoded)
        bare = _UUID_RE.search(decoded)
        instance_id = in_arn.group(1) if in_arn else (bare.group(0) if bare else raw_instance)
    if instance_id is None:
        for source in (req, resp, *(v for v in resp.values() if isinstance(v, dict))):
            for value in source.values():
                if isinstance(value, str) and "instance" in value:
                    found = _INSTANCE_IN_ARN_RE.search(unquote(unquote(value)))
                    if found:
                        instance_id = found.group(1)
                        break
            if instance_id:
                break

    if resource_type == "contact_flow_module":
        resource_id = _extract_module_id(req, resp)
    elif resource_type == "view":
        resource_id = _extract_view_id(req, resp)
    elif resource_type == "contact_flow":
        resource_id = _extract_contact_flow_id(req, resp)
    else:
        resource_id = normalize_resource_id(_first(req.get("id"), resp.get("id"), resp.get("arn")))

    if resource_id and instance_id and resource_id.lower() == instance_id.lower():
        # Should be impossible after ARN unwrapping, but exporting the wrong
        # resource silently would be far worse than a loud skip.
        logger.warning("Resource ID equals instance ID (%s); discarding", resource_id)
        resource_id = None
    logger.info("Extracted %s ids: instance=%s resource=%s", resource_type, instance_id, resource_id)
    return instance_id, resource_id


def _first(*values: Any) -> Optional[str]:
    """First non-empty string among ``values`` (None when there is none)."""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_contact_flow_id(req: Dict[str, Any], resp: Dict[str, Any]) -> Optional[str]:
    """Contact flow ID from UpdateContactFlowContent / CreateContactFlow / PublishFlowVersion."""
    raw = _first(
        req.get("contactFlowId"),
        req.get("ContactFlowId"),
        req.get("flowId"),
        resp.get("contactFlowId"),
        resp.get("ContactFlowId"),
        resp.get("contactFlowArn"),
        resp.get("ContactFlowArn"),
        resp.get("id"),
        resp.get("arn"),
    )
    return normalize_resource_id(raw) if raw else None


def _extract_module_id(req: Dict[str, Any], resp: Dict[str, Any]) -> Optional[str]:
    """Flow module ID from UpdateContactFlowModuleContent / CreateContactFlowModule."""
    raw = _first(
        req.get("contactFlowModuleId"),
        req.get("ContactFlowModuleId"),
        req.get("flowModuleId"),
        resp.get("id"),
        resp.get("Id"),
        resp.get("arn"),
        resp.get("Arn"),
    )
    return normalize_resource_id(raw) if raw else None


def _extract_view_id(req: Dict[str, Any], resp: Dict[str, Any]) -> Optional[str]:
    """View ID from UpdateViewContent / CreateView (CreateView nests under ``view``)."""
    nested = resp.get("view") or resp.get("View") or {}
    if not isinstance(nested, dict):
        nested = {}
    raw = _first(
        req.get("viewId"),
        req.get("ViewId"),
        nested.get("id"),
        nested.get("Id"),
        nested.get("arn"),
        nested.get("Arn"),
        resp.get("id"),
        resp.get("arn"),
    )
    return normalize_resource_id(raw) if raw else None


def _is_bulk_trigger(flow_name: str) -> bool:
    """Case-insensitive prefix match on ``BULK_EXPORT_TRIGGER_NAME`` (``rd-flow-bulk``).

    Prefix (not equality) so dated triggers such as ``rd-flow-bulk-20261029``
    fire too - Connect names are unique, so re-triggering needs a new name.
    """
    trigger = os.environ.get("BULK_EXPORT_TRIGGER_NAME", _DEFAULT_FLOW_TRIGGER).strip().lower()
    return bool(flow_name and trigger and flow_name.strip().lower().startswith(trigger))


def _is_module_bulk_trigger(flow_name: str) -> bool:
    """Case-insensitive prefix match on ``MODULE_BULK_EXPORT_TRIGGER_NAME`` (``rd-module-bulk``)."""
    trigger = os.environ.get("MODULE_BULK_EXPORT_TRIGGER_NAME", _DEFAULT_MODULE_TRIGGER).strip().lower()
    return bool(flow_name and trigger and flow_name.strip().lower().startswith(trigger))


def _is_view_bulk_trigger(flow_name: str) -> bool:
    """Case-insensitive prefix match on ``VIEW_BULK_EXPORT_TRIGGER_NAME`` (``rd-view-bulk``)."""
    trigger = os.environ.get("VIEW_BULK_EXPORT_TRIGGER_NAME", _DEFAULT_VIEW_TRIGGER).strip().lower()
    return bool(flow_name and trigger and flow_name.strip().lower().startswith(trigger))


def _is_export_excluded(resource_name: str) -> bool:
    """True for ANY bulk-trigger name - trigger resources are never exported.

    Checked for every resource type: a module named ``rd-flow-bulk-x`` is still
    a trigger artefact, not content worth versioning.
    """
    return (
        _is_bulk_trigger(resource_name)
        or _is_module_bulk_trigger(resource_name)
        or _is_view_bulk_trigger(resource_name)
    )


def _maybe_dispatch_bulk_export(
    resource_name: str, instance_id: str, event_name: str, context: Optional[Any] = None
) -> Optional[Dict[str, Any]]:
    """Run the bulk export matching ``resource_name``; None when it is no trigger.

    ``bulk_exporter`` is imported lazily because it imports this module.
    Module and view triggers are tested before the flow trigger so a custom
    flow trigger that happens to prefix the others cannot shadow them.
    ``context`` (the Lambda context) lets the run stop before the deadline.
    """
    if not resource_name:
        return None
    import bulk_exporter
    from connect_api_client import _get_boto3_clients

    if _is_module_bulk_trigger(resource_name):
        logger.info("Module bulk trigger %s -> exporting all modules", resource_name)
        return bulk_exporter._bulk_export_all_modules(
            _get_boto3_clients()[0], instance_id, event_name, resource_name, context=context
        )
    if _is_view_bulk_trigger(resource_name):
        logger.info("View bulk trigger %s -> exporting all views", resource_name)
        return bulk_exporter._bulk_export_all_views(
            _get_boto3_clients()[0], instance_id, event_name, resource_name, context=context
        )
    if _is_bulk_trigger(resource_name):
        logger.info("Flow bulk trigger %s -> exporting all contact flows", resource_name)
        return bulk_exporter._bulk_export_all_flows(
            _get_boto3_clients()[0], instance_id, event_name, resource_name, context=context
        )
    return None


def _maybe_mirror_deletions(
    resource_type: str, kept_names: List[str], env_name: str, instance_id: str, timestamp: str
) -> int:
    """Prune Git files whose resource no longer exists (after a complete bulk export).

    Guards, in order: ``MIRROR_DELETIONS`` must be enabled; only the three
    exported types are mirrored (their folders are the only ones the
    exporter owns - humans commit ``releases/`` and other files to the same
    repository); an empty kept list is refused (an empty listing is far more
    likely an API/permission failure than an empty instance); each publisher
    only ever touches the folder mapped to ``resource_type``. Never raises -
    deletion mirroring is housekeeping. Returns the number of Git targets
    whose mirroring failed (for the ``GitPublishFailures`` metric).
    """
    if os.environ.get("MIRROR_DELETIONS", "true").strip().lower() in ("false", "0", "no", "off"):
        logger.info("MIRROR_DELETIONS disabled; not pruning %s", resource_type)
        return 0
    if resource_type not in _MIRRORED_TYPES:
        logger.warning("Refusing to mirror deletions for %s: not an exported resource type", resource_type)
        return 0
    if not kept_names:
        logger.warning("Refusing to mirror deletions for %s: kept-names list is empty", resource_type)
        return 0
    from bitbucket_publisher import delete_stale_from_bitbucket
    from codecommit_publisher import delete_stale_from_codecommit

    # Each Git target is pruned independently: one failing never blocks the other.
    failures = 0
    for label, delete_stale in (
        ("Bitbucket", delete_stale_from_bitbucket),
        ("CodeCommit", delete_stale_from_codecommit),
    ):
        try:
            result = delete_stale(resource_type, kept_names, env_name, instance_id, timestamp)
            if result.get("deleted"):
                logger.info(
                    "Mirrored %s %s deletion(s) for %s: %s", label, len(result["deleted"]), resource_type, result["deleted"]
                )
            elif not result.get("success") and not result.get("skipped"):
                failures += 1
                logger.warning("%s deletion mirroring for %s failed: %s", label, resource_type, result.get("error"))
        except Exception as exc:  # noqa: BLE001 - housekeeping must not fail the export
            failures += 1
            logger.warning("%s deletion mirroring for %s raised: %s", label, resource_type, exc)
    return failures
