# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
resource_resolvers.py — Contact Flow Exporter

Connect UUID -> stable Name lookup tables. UUIDs are minted per instance, so
an exported flow that still contains them can never be imported elsewhere.
Names (queue name, username, prompt name, ...) are what humans and IaC keep
consistent across environments, so the exporter encodes names and the
importer resolves them back to the target's UUIDs.

Each lookup table is loaded lazily on first use (a flow typically references
3-5 resource types out of 16) and cached on the instance for the lifetime of
the warm Lambda container.

Responsibilities:
  - ResourceResolvers.resolve     : UUID -> Name for one resource type
  - ResourceResolvers.get_map     : lazy-load and cache a UUID -> Name table
  - ResourceResolvers.prime       : pre-seed a table already listed elsewhere
  - ResourceResolvers.invalidate  : forget cached tables
  - UnresolvedResourceError       : strict-mode failure raised by the engine
"""

import logging
from typing import Any, Callable, Dict, List, Optional

from botocore.exceptions import ClientError

import connect_api_client as api
from retry_utils import retry_operation

logger = logging.getLogger(__name__)


class UnresolvedResourceError(Exception):
    """A Connect UUID could not be resolved to a Name in strict mode.

    Raised by ``arn_substitution`` when ``STRICT_ARN_SUBSTITUTION=true``.
    The engine attaches ``token``, ``resource_id`` and ``instance_id``
    attributes after construction so handlers can report which reference
    blocked the export without parsing the message.
    """


def _integration_name(item: Dict[str, Any]) -> Optional[str]:
    """Derive a stable name for an integration association.

    Associations have no Name; the integrated resource's ARN tail (e.g. the
    Lex bot alias or app name) is identical across environments. The importer
    builds the same ``<IntegrationType>:<tail>`` key - keep the two in sync.
    """
    arn = item.get("IntegrationArn") or ""
    tail = arn.rsplit("/", 1)[-1] if "/" in arn else arn.rsplit(":", 1)[-1]
    if not tail:
        return None
    integration_type = item.get("IntegrationType") or "UNKNOWN"
    return f"{integration_type}:{tail}"


#: token -> list method, result key, name field (or callable), id field, extra kwargs.
_LIST_SPECS: Dict[str, Dict[str, Any]] = {
    "contact_flow": {
        "method": "list_contact_flows",
        "key": "ContactFlowSummaryList",
        "name": "Name",
        "id": "Id",
        # Every ContactFlowType - omitting this makes non-CONTACT_FLOW flows
        # unresolvable, which in strict mode fails the whole export.
        "kwargs": {
            "ContactFlowTypes": [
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
        },
    },
    "contact_flow_module": {
        "method": "list_contact_flow_modules",
        "key": "ContactFlowModulesSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {"ContactFlowModuleState": "ACTIVE"},
    },
    "queue": {
        "method": "list_queues",
        "key": "QueueSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {"QueueTypes": ["STANDARD"]},
    },
    "routing_profile": {
        "method": "list_routing_profiles",
        "key": "RoutingProfileSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    "user": {"method": "list_users", "key": "UserSummaryList", "name": "Username", "id": "Id", "kwargs": {}},
    "evaluation_form": {
        "method": "list_evaluation_forms",
        "key": "EvaluationFormSummaryList",
        "name": "Title",
        "id": "EvaluationFormId",
        "kwargs": {},
    },
    "hours_of_operation": {
        "method": "list_hours_of_operations",
        "key": "HoursOfOperationSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    "quick_connect": {
        "method": "list_quick_connects",
        "key": "QuickConnectSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    "prompt": {"method": "list_prompts", "key": "PromptSummaryList", "name": "Name", "id": "Id", "kwargs": {}},
    "security_profile": {
        "method": "list_security_profiles",
        "key": "SecurityProfileSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    "task_template": {
        "method": "list_task_templates",
        "key": "TaskTemplates",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    "view": {
        "method": "list_views",
        "key": "ViewsSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {"Type": "CUSTOMER_MANAGED"},
    },
    "agent_status": {
        "method": "list_agent_statuses",
        "key": "AgentStatusSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
    # ListPhoneNumbersV2 is not instance-path scoped; it filters by InstanceId.
    "phone_number": {
        "method": "list_phone_numbers_v2",
        "key": "ListPhoneNumbersSummaryList",
        "name": "PhoneNumber",
        "id": "PhoneNumberId",
        "kwargs": {},
        "instance_kwarg": "InstanceId",
    },
    "integration_association": {
        "method": "list_integration_associations",
        "key": "IntegrationAssociationSummaryList",
        "name": _integration_name,
        "id": "IntegrationAssociationId",
        "kwargs": {},
    },
    "data_table": {
        "method": "list_data_tables",
        "key": "DataTableSummaryList",
        "name": "Name",
        "id": "Id",
        "kwargs": {},
    },
}


class ResourceResolvers:
    """Per-instance, lazily populated UUID -> Name tables.

    One instance of this class corresponds to one Connect instance. Flows can
    reference resources in *other* instances, so callers obtain resolvers via
    ``data_table_resolver._get_resource_resolvers(instance_id)`` which caches
    one object per instance ID.
    """

    def __init__(
        self,
        instance_id: str,
        lister: Optional[Callable[..., List[Dict[str, Any]]]] = None,
    ) -> None:
        """Bind to one instance; ``lister`` is injectable for tests (defaults to the boto3 paginator loop)."""
        self.instance_id = instance_id
        self._lister = lister
        self._maps: Dict[str, Dict[str, str]] = {}
        self._failed: Dict[str, str] = {}

    @staticmethod
    def supported_types() -> List[str]:
        """Resource tokens this class can resolve (everything with a List* spec)."""
        return list(_LIST_SPECS.keys())

    def resolve(self, resource_type: str, resource_id: str) -> Optional[str]:
        """Return the Name for ``resource_id`` or None when unknown.

        Lookups are case-insensitive on the UUID because CloudTrail and some
        console exports upper-case IDs inconsistently.
        """
        if not resource_id:
            return None
        table = self.get_map(resource_type)
        return table.get(resource_id) or table.get(resource_id.lower())

    def get_map(self, resource_type: str) -> Dict[str, str]:
        """Return (loading on first use) the UUID -> Name table for a type."""
        if resource_type not in self._maps:
            self._maps[resource_type] = self._load(resource_type)
        return self._maps[resource_type]

    def prime(self, resource_type: str, mapping: Dict[str, str]) -> None:
        """Pre-seed a table.

        Used by the bulk exporter, which has already listed flows/modules/views
        and should not list them a second time (and by tests).
        """
        existing = self._maps.setdefault(resource_type, {})
        for rid, name in mapping.items():
            existing[rid] = name
            existing[rid.lower()] = name

    def invalidate(self, resource_type: Optional[str] = None) -> None:
        """Forget cached tables, e.g. after a resource was created mid-run."""
        if resource_type is None:
            self._maps.clear()
            self._failed.clear()
        else:
            self._maps.pop(resource_type, None)
            self._failed.pop(resource_type, None)

    def load_errors(self) -> Dict[str, str]:
        """Types whose listing failed.

        Surfaced in logs so strict-mode failures can be told apart from
        genuinely missing resources (an IAM gap looks like "not found").
        """
        return dict(self._failed)

    def _load(self, resource_type: str) -> Dict[str, str]:
        """List one resource type and build its table; failures degrade to empty."""
        spec = _LIST_SPECS.get(resource_type)
        if spec is None:
            logger.debug("No resolver spec for resource type %s", resource_type)
            return {}
        items = self._list_items(resource_type, spec)
        if items is None:
            return {}
        table = self._build_table(resource_type, spec, items)
        logger.info("Loaded %s %s name(s) for instance %s", len(items), resource_type, self.instance_id)
        return table

    def _list_items(self, resource_type: str, spec: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
        """Run the List* call for ``spec``; None (and a recorded error) on failure."""
        kwargs = dict(spec["kwargs"])
        kwargs[spec.get("instance_kwarg", "InstanceId")] = self.instance_id
        try:
            if self._lister is not None:
                return self._lister(spec["method"], spec["key"], **kwargs)
            # Pagination is driven manually (not via boto3 paginators) so each
            # page is retried individually and APIs newer than the bundled
            # paginator models (e.g. ListDataTables) still work.
            method = getattr(api._get_boto3_clients()[0], spec["method"])
            items: List[Dict[str, Any]] = []
            token: Optional[str] = None
            for _page in range(1000):
                call_kwargs = dict(kwargs, NextToken=token) if token else dict(kwargs)
                page = retry_operation(method, operation_name=spec["method"], **call_kwargs)
                items.extend(page.get(spec["key"], []) or [])
                token = page.get("NextToken")
                if not token:
                    break
            return items
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            self._failed[resource_type] = code or str(exc)
            logger.warning(
                "Could not list %s for instance %s (%s); UUIDs of this type will be unresolvable",
                resource_type,
                self.instance_id,
                code or exc,
            )
            return None
        except AttributeError as exc:
            # Bundled SDK predates the API (e.g. ListDataTables).
            self._failed[resource_type] = "unsupported_by_sdk"
            logger.warning("SDK does not support %s: %s", spec["method"], exc)
            return None

    def _build_table(self, resource_type: str, spec: Dict[str, Any], items: List[Dict[str, Any]]) -> Dict[str, str]:
        """UUID -> Name (both original and lower-cased keys), warning on duplicate names.

        Names are stripped because console edits occasionally leave trailing
        whitespace, which would produce a placeholder no target matches. Two
        resources sharing a name make the importer's name resolution
        ambiguous, so that is logged.
        """
        table: Dict[str, str] = {}
        seen_names: Dict[str, str] = {}
        name_field = spec["name"]
        for item in items:
            rid = item.get(spec["id"])
            raw_name = name_field(item) if callable(name_field) else item.get(name_field)
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
            if not rid or not name:
                continue
            previous = seen_names.get(name)
            if previous and previous != rid:
                logger.warning(
                    "Duplicate %s name %r in instance %s (%s and %s); importer name resolution will be ambiguous",
                    resource_type,
                    name,
                    self.instance_id,
                    previous,
                    rid,
                )
            seen_names[name] = rid
            table[rid] = name
            table[rid.lower()] = name
        return table
