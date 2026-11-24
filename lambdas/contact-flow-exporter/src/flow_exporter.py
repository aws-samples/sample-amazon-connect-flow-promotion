# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
flow_exporter.py — Contact Flow Exporter

Single-resource export pipeline: fetch content → substitute → write S3 → push Git.

Content has two sources and the choice matters. CloudTrail event detail often
carries the full updated ``Content``, which avoids a Describe round-trip and a
race where Describe returns *newer* content than the event that triggered
this run. S3 is the system of record and is written first; the Git push is
best-effort and never fails the export. ``bulk_exporter`` reuses this
pipeline, so single and bulk exports produce identical documents.

Responsibilities:
  - export_resource                  : the full pipeline for one resource
  - _get_resource_content            : choose event content vs Describe (3 paths)
  - _describe_resource_full          : Describe content + name + type info
  - _resolve_name_for_event_content  : Describe for name/type only, keep event content
  - _fetch_module_settings           : module Settings / ExternalInvocationConfiguration
  - _parse_json_content              : Connect returns Content as a JSON string
  - _apply_substitutions             : tokenise environment-specific references
  - _push_to_bitbucket_logged        : Git push with outcome logging
  - _push_to_codecommit_logged       : CodeCommit push with outcome logging
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import boto3

from arn_substitution import (
    extract_substituted_variables,
    substitute_all_arns,
    substitute_view_template_data_table_ids,
)
from bitbucket_publisher import push_to_bitbucket
from codecommit_publisher import push_to_codecommit
from connect_api_client import (
    _describe_contact_flow_module_with_retry,
    _describe_contact_flow_with_retry,
    _describe_view_with_retry,
    _get_boto3_clients,
)
from retry_utils import retry_operation

logger = logging.getLogger(__name__)

FOLDERS: Dict[str, str] = {
    "contact_flow": "contact-flows",
    "contact_flow_module": "contact-flow-modules",
    "view": "views",
}
_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9._\-]")
_FALSEY = ("false", "0", "no", "off")
_REDACTED_MARKER = "HIDDEN_DUE_TO_SECURITY_REASONS"

#: Lazy S3 client singleton (cold-start cost paid only when an export happens).
_S3_CLIENT: Optional[Any] = None


def _parse_json_content(raw: Any) -> Any:
    """Connect returns Content as a JSON string; parse so substitution sees structure.

    Empty strings become ``{}``. Unparseable content is exported as raw text
    rather than dropped: the registry pass still tokenises ARNs inside it,
    and an operator can see exactly what Connect returned. CloudTrail's
    redaction marker is treated as "no content" so Describe is used instead.
    """
    if raw is None:
        return {}
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        if _REDACTED_MARKER in raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            logger.warning("Content is not valid JSON; exporting as raw text")
            return raw
    return raw


def _fetch_module_settings(
    instance_id: str, module_id: str, connect_client: Any
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Module ``Settings`` and ``ExternalInvocationConfiguration``.

    Both live OUTSIDE ``Content`` and drive the console's Module-settings
    designer; they are never present in CloudTrail's content parameter, so
    they must be read even when the event supplied the content - fetching
    them only on the full-Describe path silently dropped them.
    """
    try:
        module = _describe_contact_flow_module_with_retry(connect_client, instance_id, module_id)
    except Exception as exc:  # noqa: BLE001 - settings are additive; content export proceeds
        logger.warning("Could not read Settings for module %s: %s", module_id, exc)
        return None, None
    settings = module.get("Settings")
    external = module.get("ExternalInvocationConfiguration")
    logger.debug("Module %s settings present=%s external=%s", module_id, bool(settings), external)
    return settings, external


def _describe_resource_full(
    instance_id: str, resource_id: str, resource_type: str, connect_client: Any
) -> Tuple[Any, Optional[str], Dict[str, Any]]:
    """Describe a resource and return ``(content, name, resource_info)``.

    ``resource_info`` differs per type and feeds the S3 payload and Git file:
    flows carry the SPECIFIC ``contact_flow_type`` (an AGENT_HOLD flow
    imported as CONTACT_FLOW fails), modules carry ``module_settings`` and
    ``external_invocation_configuration`` (read from the same Describe
    response - one call, both extras), views carry their status.
    """
    if resource_type == "contact_flow":
        data = _describe_contact_flow_with_retry(connect_client, instance_id, resource_id)
        info = {
            "contact_flow_type": data.get("Type") or "CONTACT_FLOW",
            "description": data.get("Description") or "",
            "state": data.get("State"),
            "status": data.get("Status"),
            "arn": data.get("Arn"),
            "content_source": "describe_api",
        }
        return _parse_json_content(data.get("Content")), data.get("Name"), info
    if resource_type == "contact_flow_module":
        data = _describe_contact_flow_module_with_retry(connect_client, instance_id, resource_id)
        info = {
            "contact_flow_type": "CONTACT_FLOW_MODULE",
            "description": data.get("Description") or "",
            "state": data.get("State"),
            "status": data.get("Status"),
            "arn": data.get("Arn"),
            "module_settings": data.get("Settings"),
            "external_invocation_configuration": data.get("ExternalInvocationConfiguration"),
            "content_source": "describe_api",
        }
        return _parse_json_content(data.get("Content")), data.get("Name"), info
    if resource_type == "view":
        data = _describe_view_with_retry(connect_client, instance_id, resource_id)
        info = {
            "contact_flow_type": "VIEW",
            "description": data.get("Description") or "",
            "state": None,
            "status": data.get("Status"),
            "arn": data.get("Arn"),
            "view_type": data.get("Type"),
            "content_source": "describe_api",
        }
        return data.get("Content") or {}, data.get("Name"), info
    raise ValueError(f"Unsupported resource_type: {resource_type}")


def _resolve_name_for_event_content(
    event_content: Any, event_type: str, instance_id: str, resource_id: str, resource_type: str, connect_client: Any
) -> Tuple[Any, Optional[str], Dict[str, Any]]:
    """Path 2: the event carried content but not the name - Describe for name/type ONLY.

    The event's content is kept (it is exactly what this event saved; a
    Describe could already return a later save). Module extras are read via
    ``_fetch_module_settings`` because the event never contains them.
    """
    _described_content, name, info = _describe_resource_full(instance_id, resource_id, resource_type, connect_client)
    info["content_source"] = "cloudtrail_event"
    if resource_type == "contact_flow_module" and info.get("module_settings") is None:
        info["module_settings"], info["external_invocation_configuration"] = _fetch_module_settings(
            instance_id, resource_id, connect_client
        )
    logger.info(
        "%s: using CloudTrail content for %s %s; name %r resolved via Describe",
        event_type,
        resource_type,
        resource_id,
        name,
    )
    return event_content, name, info


def _get_resource_content(
    event_content: Any,
    event_resource_name: Optional[str],
    event_type: str,
    instance_id: str,
    resource_id: str,
    resource_type: str,
    connect_client: Any,
    event_request: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, Optional[str], Dict[str, Any]]:
    """Dispatcher for the three content-source paths.

    1. content AND name in the event -> use the event directly
       (``content_source: "cloudtrail_event"``), type/description from the request;
    2. content but no name -> ``_resolve_name_for_event_content``;
    3. no content -> ``_describe_resource_full`` (``content_source: "describe_api"``).
    """
    request = event_request or {}
    content = _parse_json_content(event_content) if event_content not in (None, "", {}) else None
    if content not in (None, {}) and event_resource_name:
        info: Dict[str, Any] = {
            "description": request.get("description") or request.get("Description") or "",
            "state": request.get("state"),
            "status": request.get("status"),
            "content_source": "cloudtrail_event",
        }
        if resource_type == "contact_flow":
            info["contact_flow_type"] = request.get("type") or request.get("Type") or "CONTACT_FLOW"
        elif resource_type == "contact_flow_module":
            info["contact_flow_type"] = "CONTACT_FLOW_MODULE"
            settings = request.get("settings") or request.get("Settings")
            external = request.get("externalInvocationConfiguration") or request.get("ExternalInvocationConfiguration")
            if settings is None:
                settings, fetched_external = _fetch_module_settings(instance_id, resource_id, connect_client)
                external = external if external is not None else fetched_external
            info["module_settings"], info["external_invocation_configuration"] = settings, external
        else:
            info["contact_flow_type"] = "VIEW"
        logger.info("%s: using CloudTrail content and name for %s %r", event_type, resource_type, event_resource_name)
        return content, event_resource_name, info
    if content not in (None, {}):
        return _resolve_name_for_event_content(
            content, event_type, instance_id, resource_id, resource_type, connect_client
        )
    return _describe_resource_full(instance_id, resource_id, resource_type, connect_client)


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
    event_content: Any = None,
    event_resource_name: Optional[str] = None,
    event_request: Optional[Dict[str, Any]] = None,
    connect_client: Any = None,
    timestamp: Optional[str] = None,
    resolved: Optional[Tuple[Any, Optional[str], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Export one resource: content -> substitution -> S3 (system of record) -> Git.

    ``resolved`` lets the caller pass a ``(content, name, info)`` triple it has
    already fetched (the handler needs the name first to detect bulk
    triggers) so no second Describe is made. Raises ``UnresolvedResourceError``
    in strict mode - deliberately loud, since a template that silently
    references the source environment is worse than no template.
    """
    global _S3_CLIENT
    if connect_client is None:
        connect_client = _get_boto3_clients()[0]
    raw_content, name, info = resolved or _get_resource_content(
        event_content,
        event_resource_name,
        event_name,
        instance_id,
        resource_id,
        resource_type,
        connect_client,
        event_request,
    )
    name = name or resource_id
    folder = FOLDERS[resource_type]
    ts = timestamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if isinstance(raw_content, dict) and resource_type != "view" and not raw_content.get("Actions"):
        logger.warning("%s %s has no Actions - exporting anyway", resource_type, name)

    content, counts = _apply_substitutions(raw_content, resource_type, instance_id)
    placeholders = extract_substituted_variables(content) if counts else []
    payload: Dict[str, Any] = {
        "event_name": event_name,
        "resource_type": resource_type,
        "instance_id": instance_id,
        "resource_id": resource_id,
        "resource_name": name,
        "exported_at": ts,
        "arn_substitution_enabled": os.environ.get("ENABLE_ARN_SUBSTITUTION", "true").strip().lower() not in _FALSEY,
        "arn_substitutions": counts,
        "content_source": info.get("content_source", "describe_api"),
        "contact_flow_type": info.get("contact_flow_type"),
        "description": info.get("description") or "",
        "content": content,
    }
    if resource_type == "contact_flow_module":
        payload["module_settings"] = info.get("module_settings")
        payload["external_invocation_configuration"] = info.get("external_invocation_configuration")

    prefix = os.environ.get("S3_PREFIX", "connect-exports").strip("/")
    env_name = os.environ["INFRA_ENV"]
    safe = _UNSAFE_KEY_CHARS.sub("_", name.strip().replace("/", "-").replace(" ", "_"))
    key = "/".join(([prefix] if prefix else []) + [folder, env_name, instance_id, f"{safe}_{ts}.json"])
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
    logger.info(
        "Exported %s %s to s3://%s/%s (%s substitution(s), %s distinct placeholder(s), source=%s)",
        resource_type,
        name,
        os.environ.get("S3_BUCKET"),
        key,
        sum(counts.values()),
        len(placeholders),
        payload["content_source"],
    )

    git_result = _push_to_bitbucket_logged(resource_type, name, payload, instance_id, env_name)
    codecommit_result = _push_to_codecommit_logged(resource_type, name, payload, instance_id, env_name)
    return {
        "success": True,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "resource_name": name,
        "s3_key": key,
        "arn_substitutions": counts,
        "content_source": payload["content_source"],
        "git": git_result,
        "codecommit": codecommit_result,
        "payload": payload,
    }
