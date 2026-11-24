# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
connect_api_client.py — Contact Flow Exporter

boto3 client factory plus retry-wrapped Describe*/List* wrappers for the three
exported resource types. Every call goes through ``retry_operation`` because
Connect throttles List* and Describe* calls at low TPS and a bulk export makes
hundreds of them. Listing always paginates fully - a partially listed instance
would make deletion mirroring prune files for resources that still exist.

Responsibilities:
  - _get_boto3_clients                              : lazy, cached (connect, s3) clients
  - _describe_contact_flow_with_retry               : DescribeContactFlow -> ContactFlow
  - _describe_contact_flow_module_with_retry        : DescribeContactFlowModule -> ContactFlowModule
  - _describe_view_with_retry                       : DescribeView -> View
  - _list_contact_flows_paginated_with_retry        : every flow summary (all 10 types)
  - _list_contact_flow_modules_paginated_with_retry : every module summary
  - _list_views_paginated_with_retry                : every customer-managed view summary
"""

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import boto3
from botocore.config import Config

from retry_utils import retry_operation

logger = logging.getLogger(__name__)

#: Every ContactFlowType. ListContactFlows silently defaults to CONTACT_FLOW
#: when the filter is omitted, hiding queue/whisper/hold/transfer/campaign flows.
ALL_CONTACT_FLOW_TYPES: List[str] = [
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

#: Hard stop for a List* loop. Connect has been seen to return the same
#: NextToken twice under throttling; without a cap the Lambda would spin until
#: its timeout and the bulk export would be lost entirely.
_MAX_PAGES = 1000
_PAGE_SIZE = 100

_CONNECT_CLIENT: Optional[Any] = None
_S3_CLIENT: Optional[Any] = None


def _get_boto3_clients() -> Tuple[Any, Any]:
    """Return the cached ``(connect, s3)`` boto3 clients, creating them on first use.

    Created lazily so importing this module (e.g. in tests) never needs
    credentials, and reused across warm invocations to avoid TLS set-up cost.
    SDK-level retries are kept low because ``retry_operation`` owns the
    retry policy; two layers of retries at full depth would multiply waits.
    """
    global _CONNECT_CLIENT, _S3_CLIENT
    region = os.environ.get("AWS_REGION", "us-east-1")
    if _CONNECT_CLIENT is None:
        _CONNECT_CLIENT = boto3.client(
            "connect",
            region_name=region,
            config=Config(
                retries={"max_attempts": 2, "mode": "standard"},
                connect_timeout=10,
                read_timeout=30,
                user_agent_extra="connect-flow-promotion-exporter",
            ),
        )
        logger.debug("Created Connect client for %s", region)
    if _S3_CLIENT is None:
        _S3_CLIENT = boto3.client("s3", region_name=region)
    return _CONNECT_CLIENT, _S3_CLIENT


def _describe_contact_flow_with_retry(connect_client: Any, instance_id: str, flow_id: str) -> Dict[str, Any]:
    """Return the ``ContactFlow`` structure for ``flow_id`` (bare UUID only).

    The caller must normalise the ID first: DescribeContactFlow rejects a
    qualified ID (``<uuid>:$SAVED``) with ``InvalidRequestException``.
    """
    response = retry_operation(
        connect_client.describe_contact_flow,
        InstanceId=instance_id,
        ContactFlowId=flow_id,
        operation_name="describe_contact_flow",
    )
    return response["ContactFlow"]


def _describe_contact_flow_module_with_retry(connect_client: Any, instance_id: str, module_id: str) -> Dict[str, Any]:
    """Return the ``ContactFlowModule`` structure (incl. Settings when present).

    ``Settings`` and ``ExternalInvocationConfiguration`` sit beside
    ``Content``; they are what the console's Module-settings designer edits,
    so the exporter must carry them through to Git.
    """
    response = retry_operation(
        connect_client.describe_contact_flow_module,
        InstanceId=instance_id,
        ContactFlowModuleId=module_id,
        operation_name="describe_contact_flow_module",
    )
    return response["ContactFlowModule"]


def _describe_view_with_retry(connect_client: Any, instance_id: str, view_id: str) -> Dict[str, Any]:
    """Return the ``View`` structure for ``view_id``.

    ``Content`` of a view is already a dict (``Template`` + ``Actions``),
    unlike flow content which is a JSON string.
    """
    response = retry_operation(
        connect_client.describe_view, InstanceId=instance_id, ViewId=view_id, operation_name="describe_view"
    )
    return response["View"]


def _list_contact_flows_paginated_with_retry(
    connect_client: Any, instance_id: str, flow_types: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    """Every flow summary for ``flow_types`` (default: all 10), each page retried.

    ``ContactFlowTypes`` is always passed explicitly - omitting it makes the
    API return CONTACT_FLOW only. A repeated NextToken stops the loop with a
    warning instead of spinning until the Lambda timeout.
    """
    items: List[Dict[str, Any]] = []
    token: Optional[str] = None
    seen: set = set()
    pages = 0
    types = list(flow_types or ALL_CONTACT_FLOW_TYPES)
    while True:
        kwargs: Dict[str, Any] = {"InstanceId": instance_id, "ContactFlowTypes": types, "MaxResults": _PAGE_SIZE}
        if token:
            kwargs["NextToken"] = token
        page = retry_operation(
            connect_client.list_contact_flows,
            operation_name=f"list_contact_flows{types if len(types) == 1 else ''}",
            **kwargs,
        )
        pages += 1
        items.extend(page.get("ContactFlowSummaryList", []) or [])
        token = page.get("NextToken")
        if not token:
            break
        if token in seen or pages >= _MAX_PAGES:
            logger.warning("list_contact_flows: stopping after %s page(s); listing may be incomplete", pages)
            break
        seen.add(token)
    logger.debug("list_contact_flows%s: %s flow(s) over %s page(s)", types, len(items), pages)
    return items


def _list_contact_flow_modules_paginated_with_retry(
    connect_client: Any, instance_id: str, state: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Every module summary (optionally filtered by ``ContactFlowModuleState``), each page retried."""
    items: List[Dict[str, Any]] = []
    token: Optional[str] = None
    pages = 0
    while True:
        kwargs: Dict[str, Any] = {"InstanceId": instance_id, "MaxResults": _PAGE_SIZE}
        if state:
            kwargs["ContactFlowModuleState"] = state
        if token:
            kwargs["NextToken"] = token
        page = retry_operation(
            connect_client.list_contact_flow_modules, operation_name="list_contact_flow_modules", **kwargs
        )
        pages += 1
        items.extend(page.get("ContactFlowModulesSummaryList", []) or [])
        token = page.get("NextToken")
        if not token or pages >= _MAX_PAGES:
            break
    logger.debug("list_contact_flow_modules: %s module(s) over %s page(s)", len(items), pages)
    return items


def _list_views_paginated_with_retry(
    connect_client: Any, instance_id: str, view_type: Optional[str] = "CUSTOMER_MANAGED"
) -> List[Dict[str, Any]]:
    """Every view summary of ``view_type`` (customer-managed by default), each page retried.

    AWS-managed views share one ARN per region and are never exported.
    """
    items: List[Dict[str, Any]] = []
    token: Optional[str] = None
    pages = 0
    while True:
        kwargs: Dict[str, Any] = {"InstanceId": instance_id, "MaxResults": _PAGE_SIZE}
        if view_type:
            kwargs["Type"] = view_type
        if token:
            kwargs["NextToken"] = token
        page = retry_operation(connect_client.list_views, operation_name="list_views", **kwargs)
        pages += 1
        items.extend(page.get("ViewsSummaryList", []) or [])
        token = page.get("NextToken")
        if not token or pages >= _MAX_PAGES:
            break
    logger.debug("list_views: %s view(s) over %s page(s)", len(items), pages)
    return items
