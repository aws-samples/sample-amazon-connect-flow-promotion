# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Amazon Connect Client for Contact Flow Importer

Handles creation and update of contact flows, flow modules and views in the
target Amazon Connect instance. One get/create/update triplet per resource
type, every call retry-wrapped (Connect throttles control-plane APIs at low
TPS and a batch import issues hundreds of calls).

The single most important rule lives in ``get_flow_by_name``: it ALWAYS passes
``ContactFlowTypes`` to ``ListContactFlows``. The API silently defaults to
``CONTACT_FLOW`` when the filter is omitted, so an ``AGENT_HOLD`` flow would
match a same-named ``CONTACT_FLOW`` and the following
``UpdateContactFlowContent`` fails with ``InvalidContactFlowException: Action
... is not supported in contact flow type contactFlow``.

Responsibilities:
  - get_flow_by_name        : type-scoped, paginated, cached flow lookup
  - create_flow             : CreateContactFlow (+ type-scoped re-lookup on duplicate)
  - update_flow_content     : UpdateContactFlowContent
  - describe_flow           : DescribeContactFlow
  - get_module_by_name      : paginated, cached module lookup
  - create_module           : CreateContactFlowModule incl. Settings / ExternalInvocationConfiguration
  - update_module_content   : UpdateContactFlowModuleContent (Settings re-applied)
  - update_module_metadata  : UpdateContactFlowModuleMetadata
  - get_view_by_name        : paginated, cached customer-managed view lookup
  - create_view             : CreateView
  - update_view_content     : UpdateViewContent
  - describe_module         : DescribeContactFlowModule
  - describe_view           : DescribeView ($LATEST, then $SAVED for never-published views)
  - create_version          : CreateContactFlowVersion / CreateContactFlowModuleVersion / CreateViewVersion
  - find_alias              : ListContactFlowAliases / ListContactFlowModuleAliases, matched by name
  - create_alias            : CreateContactFlowAlias / CreateContactFlowModuleAlias
  - update_alias            : UpdateContactFlowAlias / UpdateContactFlowModuleAlias
  - delete_alias            : DeleteContactFlowAlias / DeleteContactFlowModuleAlias

Previous state for a rollback is written back with the ordinary update
calls (``update_flow_content`` / ``update_module_content`` /
``update_view_content``): a restore is an overwrite with older content.
"""

import json
import logging
import os
import uuid
from typing import Any, Dict, List, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ParamValidationError

from retry_utils import retry_operation
from utils.errors import FlowValidationError

logger = logging.getLogger(__name__)

#: Per resource type: version API, its ID parameter, and the alias APIs with
#: their version parameter and summary list key (flows and modules only).
_VERSION_API: Dict[str, Dict[str, str]] = {
    "contact_flow": {"method": "create_contact_flow_version", "id": "ContactFlowId", "description": "Description"},
    "contact_flow_module": {
        "method": "create_contact_flow_module_version",
        "id": "ContactFlowModuleId",
        "description": "Description",
    },
    "view": {"method": "create_view_version", "id": "ViewId", "description": "VersionDescription"},
}
_ALIAS_API: Dict[str, Dict[str, str]] = {
    "contact_flow": {
        "id": "ContactFlowId",
        "version": "ContactFlowVersion",
        "list": "list_contact_flow_aliases",
        "list_key": "ContactFlowAliasSummaryList",
        "create": "create_contact_flow_alias",
        "update": "update_contact_flow_alias",
        "delete": "delete_contact_flow_alias",
    },
    "contact_flow_module": {
        "id": "ContactFlowModuleId",
        "version": "ContactFlowModuleVersion",
        "list": "list_contact_flow_module_aliases",
        "list_key": "ContactFlowModuleAliasSummaryList",
        "create": "create_contact_flow_module_alias",
        "update": "update_contact_flow_module_alias",
        "delete": "delete_contact_flow_module_alias",
    },
}
#: DescribeView errors meaning "no published ($LATEST) content" - the view is retried as ``:$SAVED``.
_VIEW_NOT_PUBLISHED_CODES = ("ResourceNotFoundException", "InvalidRequestException", "InvalidParameterException")


class ConnectClient:
    """Thin, retry-wrapped Connect client bound to one target instance.

    Name lookups are cached per instance of this class (one per Lambda
    invocation): a batch of 100 flows would otherwise list the whole instance
    100 times. Every create registers the new resource in the cache so later
    lookups in the same run see it without another List call.
    """

    #: Every ContactFlowType. Passed explicitly on every ListContactFlows call.
    _ALL_CONTACT_FLOW_TYPES: List[str] = [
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

    def __init__(self, instance_id: str, region: Optional[str] = None, client: Optional[Any] = None) -> None:
        """Bind to ``instance_id``; ``client`` is injectable for tests (MagicMock / Stubber).

        SDK-level retries are kept low because ``retry_operation`` owns the
        retry policy; two layers of retries at full depth would multiply waits
        past the Lambda timeout during a throttling burst.
        """
        if not instance_id:
            raise ValueError("ConnectClient requires a target instance_id")
        self.instance_id = instance_id
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self.client = client or boto3.client(
            "connect",
            region_name=self.region,
            config=Config(
                retries={"max_attempts": 2, "mode": "standard"},
                connect_timeout=10,
                read_timeout=60,
                user_agent_extra="connect-flow-promotion-importer",
            ),
        )
        # (lower-cased name, flow type) -> flow summary
        self._flow_cache: Dict[Any, Dict[str, Any]] = {}
        self._module_cache: Dict[str, Dict[str, Any]] = {}
        self._view_cache: Dict[str, Dict[str, Any]] = {}
        self._listed: Dict[str, bool] = {}

    # ------------------------------------------------------------------ flows
    def get_flow_by_name(self, flow_name: str, flow_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Return ``{Id, Arn, Name, ContactFlowType, ContactFlowState}`` or None.

        ``flow_type`` given -> ``ContactFlowTypes=[flow_type]``; otherwise the
        full 10-value list. The kwarg is NEVER omitted (see module docstring).
        Exact name matches win; a case-insensitive match is accepted with a
        warning because console renames sometimes only change case.
        """
        if not flow_name:
            return None
        types = [flow_type] if flow_type else list(self._ALL_CONTACT_FLOW_TYPES)
        cache_key = (flow_name.lower(), flow_type or "*")
        if cache_key in self._flow_cache:
            return self._flow_cache[cache_key]
        exact: Optional[Dict[str, Any]] = None
        folded: List[Dict[str, Any]] = []
        token: Optional[str] = None
        pages = 0
        while True:
            kwargs: Dict[str, Any] = {
                "InstanceId": self.instance_id,
                "ContactFlowTypes": types,
                "MaxResults": 100,
            }
            if token:
                kwargs["NextToken"] = token
            page = retry_operation(self.client.list_contact_flows, operation_name="list_contact_flows", **kwargs)
            pages += 1
            for summary in page.get("ContactFlowSummaryList", []) or []:
                name = summary.get("Name") or ""
                if summary.get("ContactFlowState") == "ARCHIVED":
                    continue
                if name == flow_name and exact is None:
                    exact = summary
                elif name.lower() == flow_name.lower():
                    folded.append(summary)
            token = page.get("NextToken")
            if not token or exact is not None or pages >= 1000:
                break
        match = exact or (folded[0] if len(folded) == 1 else None)
        if exact is None and len(folded) > 1:
            logger.warning(
                "Flow name %r matches %s flows case-insensitively (%s); refusing to guess",
                flow_name,
                len(folded),
                [f.get("Name") for f in folded],
            )
        elif exact is None and match is not None:
            logger.warning("Flow %r matched case-insensitively as %r", flow_name, match.get("Name"))
        if match is not None:
            self._flow_cache[cache_key] = match
            self._flow_cache[(flow_name.lower(), match.get("ContactFlowType") or "*")] = match
        logger.debug("get_flow_by_name(%s, %s) -> %s", flow_name, types, (match or {}).get("Id"))
        return match

    def create_flow(
        self,
        name: str,
        flow_type: str,
        content: Any,
        description: str = "",
        status: str = "PUBLISHED",
    ) -> Dict[str, Any]:
        """Create a flow and return its summary (``Id``/``Arn``/``Name``/``ContactFlowType``).

        ``DuplicateResourceException`` means our name lookup missed - usually
        because a lookup was made with the wrong type scope. The cache is
        dropped and the name re-checked **with the same type**; blindly
        retrying the create would fail identically. A flow of the same name
        but a *different* type can never be updated with this content, so that
        is reported as a validation error naming both types.
        """
        if flow_type not in self._ALL_CONTACT_FLOW_TYPES:
            raise FlowValidationError(f"{name}: unknown ContactFlowType {flow_type}")
        body = content if isinstance(content, str) else json.dumps(content)
        kwargs: Dict[str, Any] = {
            "InstanceId": self.instance_id,
            "Name": name,
            "Type": flow_type,
            "Content": body,
            "Status": status,
        }
        if description:
            kwargs["Description"] = description[:500]
        try:
            response = retry_operation(self.client.create_contact_flow, operation_name="create_contact_flow", **kwargs)
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") != "DuplicateResourceException":
                raise
            self._flow_cache = {k: v for k, v in self._flow_cache.items() if k[0] != name.lower()}
            existing = self.get_flow_by_name(name, flow_type)
            if existing is not None:
                logger.warning("create_flow(%s): already exists as %s; using existing", name, existing.get("Id"))
                return dict(existing, Duplicate=True)
            other = self.get_flow_by_name(name)
            if other is not None:
                raise FlowValidationError(
                    f"{name}: exists in target as {other.get('ContactFlowType')}, export is {flow_type}"
                ) from exc
            raise
        summary = {
            "Id": response.get("ContactFlowId"),
            "Arn": response.get("ContactFlowArn"),
            "Name": name,
            "ContactFlowType": flow_type,
            "ContactFlowState": "ACTIVE",
        }
        self._flow_cache[(name.lower(), flow_type)] = summary
        self._flow_cache[(name.lower(), "*")] = summary
        logger.info("Created %s flow %s (%s)", flow_type, name, summary["Id"])
        return summary

    def update_flow_content(self, flow_id: str, content: Any) -> Dict[str, Any]:
        """Overwrite a flow's content; Connect validates the whole flow here.

        Content is serialised compactly - the 256 KB API limit is measured on
        the request body and indentation alone can push a large flow over it.
        """
        body = content if isinstance(content, str) else json.dumps(content, separators=(",", ":"))
        if len(body.encode("utf-8")) > 256_000:
            logger.warning("Flow %s content is %s bytes - close to the 256 KB Connect limit", flow_id, len(body))
        response = retry_operation(
            self.client.update_contact_flow_content,
            operation_name="update_contact_flow_content",
            InstanceId=self.instance_id,
            ContactFlowId=flow_id,
            Content=body,
        )
        logger.debug("Updated content of flow %s", flow_id)
        return response or {}

    def describe_flow(self, flow_id: str) -> Dict[str, Any]:
        """Return the ``ContactFlow`` structure (``Content`` parsed to a dict when possible)."""
        response = retry_operation(
            self.client.describe_contact_flow,
            operation_name="describe_contact_flow",
            InstanceId=self.instance_id,
            ContactFlowId=flow_id,
        )
        flow = dict(response.get("ContactFlow") or {})
        if isinstance(flow.get("Content"), str):
            try:
                flow["Content"] = json.loads(flow["Content"])
            except ValueError:
                logger.warning("Flow %s returned non-JSON content", flow_id)
        return flow

    # ------------------------------------------------------------------ modules
    def get_module_by_name(self, module_name: str) -> Optional[Dict[str, Any]]:
        """Return ``{Id, Arn, Name, State}`` for an ACTIVE module, or None.

        The whole module list is loaded once and cached: modules are few
        (tens) and looked up repeatedly - once per ``InvokeFlowModule``.
        """
        if not module_name:
            return None
        if not self._listed.get("module"):
            token: Optional[str] = None
            while True:
                kwargs: Dict[str, Any] = {
                    "InstanceId": self.instance_id,
                    "ContactFlowModuleState": "ACTIVE",
                    "MaxResults": 100,
                }
                if token:
                    kwargs["NextToken"] = token
                page = retry_operation(
                    self.client.list_contact_flow_modules, operation_name="list_contact_flow_modules", **kwargs
                )
                for summary in page.get("ContactFlowModulesSummaryList", []) or []:
                    if summary.get("Name"):
                        self._module_cache.setdefault(summary["Name"].lower(), summary)
                token = page.get("NextToken")
                if not token:
                    break
            self._listed["module"] = True
        return self._module_cache.get(module_name.lower())

    def create_module(
        self,
        name: str,
        description: str,
        content: Any,
        settings: Optional[str] = None,
        external_invocation_configuration: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create a module; ``Settings`` / ``ExternalInvocationConfiguration`` sit outside Content.

        They drive the console's Module-settings designer; dropping them
        loses the module's input/output schema. If the bundled SDK predates
        these parameters (``ParamValidationError``) the create is retried
        without them and the omission is logged loudly, rather than failing.
        """
        kwargs: Dict[str, Any] = {
            "InstanceId": self.instance_id,
            "Name": name,
            "Content": content if isinstance(content, str) else json.dumps(content),
            "ClientToken": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.instance_id}/module/{name}")),
        }
        if description:
            kwargs["Description"] = description[:500]
        if settings:
            kwargs["Settings"] = settings if isinstance(settings, str) else json.dumps(settings)
        if external_invocation_configuration:
            kwargs["ExternalInvocationConfiguration"] = external_invocation_configuration
        try:
            response = retry_operation(
                self.client.create_contact_flow_module, operation_name="create_contact_flow_module", **kwargs
            )
        except ParamValidationError as exc:
            dropped = [k for k in ("Settings", "ExternalInvocationConfiguration") if k in kwargs]
            if not dropped:
                raise
            logger.error("SDK rejected %s for module %s (%s); creating without them", dropped, name, exc)
            for key in dropped:
                kwargs.pop(key)
            response = retry_operation(
                self.client.create_contact_flow_module, operation_name="create_contact_flow_module", **kwargs
            )
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") != "DuplicateResourceException":
                raise
            self._listed.pop("module", None)
            self._module_cache.pop(name.lower(), None)
            existing = self.get_module_by_name(name)
            if existing is None:
                raise
            logger.warning("create_module(%s): already exists as %s; using existing", name, existing.get("Id"))
            return dict(existing, Duplicate=True)
        summary = {"Id": response.get("Id"), "Arn": response.get("Arn"), "Name": name, "State": "ACTIVE"}
        self._module_cache[name.lower()] = summary
        logger.info("Created module %s (%s)", name, summary["Id"])
        return summary

    def update_module_content(self, module_id: str, content: Any, settings: Optional[str] = None) -> Dict[str, Any]:
        """Overwrite module content and re-apply ``Settings`` in the same call.

        Settings are re-sent on every update: a content update without them
        leaves a stub's empty schema in place and the module designer then
        shows no inputs/outputs.
        """
        kwargs: Dict[str, Any] = {
            "InstanceId": self.instance_id,
            "ContactFlowModuleId": module_id,
            "Content": content if isinstance(content, str) else json.dumps(content, separators=(",", ":")),
        }
        if settings:
            kwargs["Settings"] = settings if isinstance(settings, str) else json.dumps(settings)
        try:
            response = retry_operation(
                self.client.update_contact_flow_module_content,
                operation_name="update_contact_flow_module_content",
                **kwargs,
            )
        except ParamValidationError as exc:
            if "Settings" not in kwargs:
                raise
            logger.error("SDK rejected Settings for module %s (%s); updating content only", module_id, exc)
            kwargs.pop("Settings")
            response = retry_operation(
                self.client.update_contact_flow_module_content,
                operation_name="update_contact_flow_module_content",
                **kwargs,
            )
        return response or {}

    def update_module_metadata(
        self,
        module_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Rename / re-describe / (de)activate a module; no-op when nothing is given."""
        kwargs: Dict[str, Any] = {"InstanceId": self.instance_id, "ContactFlowModuleId": module_id}
        if name:
            kwargs["Name"] = name
        if description is not None:
            kwargs["Description"] = description[:500]
        if state:
            kwargs["State"] = state
        if len(kwargs) == 2:
            return {}
        response = retry_operation(
            self.client.update_contact_flow_module_metadata,
            operation_name="update_contact_flow_module_metadata",
            **kwargs,
        )
        if name:
            for key, summary in list(self._module_cache.items()):
                if summary.get("Id") == module_id:
                    self._module_cache.pop(key)
                    self._module_cache[name.lower()] = dict(summary, Name=name)
        return response or {}

    # ------------------------------------------------------------------ views
    def get_view_by_name(self, view_name: str) -> Optional[Dict[str, Any]]:
        """Return ``{Id, Arn, Name, ...}`` for a CUSTOMER_MANAGED view, or None.

        AWS-managed views share one ARN across instances and are never
        created or updated by the importer, so only customer-managed views
        are listed.
        """
        if not view_name:
            return None
        if not self._listed.get("view"):
            token: Optional[str] = None
            while True:
                kwargs: Dict[str, Any] = {"InstanceId": self.instance_id, "Type": "CUSTOMER_MANAGED", "MaxResults": 100}
                if token:
                    kwargs["NextToken"] = token
                page = retry_operation(self.client.list_views, operation_name="list_views", **kwargs)
                for summary in page.get("ViewsSummaryList", []) or []:
                    if summary.get("Name"):
                        self._view_cache.setdefault(summary["Name"].lower(), summary)
                token = page.get("NextToken")
                if not token:
                    break
            self._listed["view"] = True
        return self._view_cache.get(view_name.lower())

    def create_view(
        self, name: str, description: str, content: Dict[str, Any], status: str = "PUBLISHED"
    ) -> Dict[str, Any]:
        """Create a customer-managed view; ``content`` must already be write-shaped.

        A deterministic ``ClientToken`` makes a retried create idempotent - a
        timeout after Connect accepted the request would otherwise produce a
        ``DuplicateResourceException`` on the retry.
        """
        kwargs: Dict[str, Any] = {
            "InstanceId": self.instance_id,
            "Name": name,
            "Status": status,
            "Content": content,
            "ClientToken": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.instance_id}/view/{name}")),
        }
        if description:
            kwargs["Description"] = description[:500]
        try:
            response = retry_operation(self.client.create_view, operation_name="create_view", **kwargs)
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") != "DuplicateResourceException":
                raise
            self._listed.pop("view", None)
            self._view_cache.pop(name.lower(), None)
            existing = self.get_view_by_name(name)
            if existing is None:
                raise
            logger.warning("create_view(%s): already exists as %s; using existing", name, existing.get("Id"))
            return dict(existing, Duplicate=True)
        view = response.get("View") or {}
        summary = {"Id": view.get("Id"), "Arn": view.get("Arn"), "Name": name, "Status": status}
        self._view_cache[name.lower()] = summary
        logger.info("Created view %s (%s)", name, summary["Id"])
        return summary

    def update_view_content(self, view_id: str, content: Dict[str, Any], status: str = "PUBLISHED") -> Dict[str, Any]:
        """Overwrite a view's ``Template``/``Actions`` and publish it.

        ``status='PUBLISHED'`` creates a new published version; ``SAVED``
        would leave the running agent workspace on the old template.
        """
        response = retry_operation(
            self.client.update_view_content,
            operation_name="update_view_content",
            InstanceId=self.instance_id,
            ViewId=view_id,
            Status=status,
            Content=content,
        )
        return (response or {}).get("View") or {}

    # ------------------------------------------------------------------ describe (current state)
    def describe_module(self, module_id: str) -> Dict[str, Any]:
        """Return the ``ContactFlowModule`` structure (``Content`` parsed; ``Settings`` stays a string).

        ``Settings`` is kept verbatim because it is written back verbatim on
        a restore; parsing and re-serialising could reorder a schema the
        module designer relies on.
        """
        response = retry_operation(
            self.client.describe_contact_flow_module,
            operation_name="describe_contact_flow_module",
            InstanceId=self.instance_id,
            ContactFlowModuleId=module_id,
        )
        module = dict(response.get("ContactFlowModule") or {})
        if isinstance(module.get("Content"), str):
            try:
                module["Content"] = json.loads(module["Content"])
            except ValueError:
                logger.warning("Module %s returned non-JSON content", module_id)
        return module

    def describe_view(self, view_id: str) -> Dict[str, Any]:
        """Return the ``View`` structure: its published (``$LATEST``) content, else its ``$SAVED`` draft.

        DescribeView without a qualifier fails for a view that was never
        published; the draft is then the only state there is to compare
        against or restore.
        """
        try:
            response = retry_operation(
                self.client.describe_view, operation_name="describe_view", InstanceId=self.instance_id, ViewId=view_id
            )
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") not in _VIEW_NOT_PUBLISHED_CODES:
                raise
            response = retry_operation(
                self.client.describe_view,
                operation_name="describe_view",
                InstanceId=self.instance_id,
                ViewId=f"{view_id}:$SAVED",
            )
        return dict((response or {}).get("View") or {})

    # ------------------------------------------------------------------ versions and aliases
    def create_version(self, resource_type: str, resource_id: str, description: str) -> Optional[int]:
        """Publish an immutable version of the resource's current content; returns its number.

        Raises whatever Connect raises (quota, permission, a flow that was
        never published) - callers decide whether that is fatal.
        """
        api = _VERSION_API[resource_type]
        kwargs: Dict[str, Any] = {"InstanceId": self.instance_id, api["id"]: resource_id}
        if description:
            kwargs[api["description"]] = description[:250]
        method = getattr(self.client, api["method"])
        response = retry_operation(method, operation_name=api["method"], **kwargs) or {}
        version = response.get("Version")
        if version is None:
            version = (response.get("View") or {}).get("Version")
        logger.info("Created version %s of %s %s", version, resource_type, resource_id)
        return int(version) if version is not None else None

    def find_alias(self, resource_type: str, resource_id: str, alias_name: str) -> Optional[Dict[str, Any]]:
        """Alias summary ``{AliasId, AliasName, Version, ...}`` named ``alias_name``, or None (paginated)."""
        api = _ALIAS_API[resource_type]
        method = getattr(self.client, api["list"])
        token: Optional[str] = None
        while True:
            kwargs: Dict[str, Any] = {"InstanceId": self.instance_id, api["id"]: resource_id, "MaxResults": 100}
            if token:
                kwargs["NextToken"] = token
            page = retry_operation(method, operation_name=api["list"], **kwargs) or {}
            for summary in page.get(api["list_key"], []) or []:
                if summary.get("AliasName") == alias_name:
                    return summary
            token = page.get("NextToken")
            if not token:
                return None

    def create_alias(
        self, resource_type: str, resource_id: str, alias_name: str, version: int, description: str = ""
    ) -> Optional[str]:
        """Create alias ``alias_name`` pointing at ``version``; returns the new alias ID."""
        api = _ALIAS_API[resource_type]
        kwargs: Dict[str, Any] = {
            "InstanceId": self.instance_id,
            api["id"]: resource_id,
            api["version"]: int(version),
            "AliasName": alias_name,
        }
        if description:
            kwargs["Description"] = description[:250]
        response = retry_operation(getattr(self.client, api["create"]), operation_name=api["create"], **kwargs) or {}
        return response.get("Id")

    def update_alias(self, resource_type: str, resource_id: str, alias_id: str, version: int) -> None:
        """Point an existing alias at ``version``."""
        api = _ALIAS_API[resource_type]
        retry_operation(
            getattr(self.client, api["update"]),
            operation_name=api["update"],
            InstanceId=self.instance_id,
            AliasId=alias_id,
            **{api["id"]: resource_id, api["version"]: int(version)},
        )

    def delete_alias(self, resource_type: str, resource_id: str, alias_id: str) -> None:
        """Delete an alias (used only to undo an alias created moments earlier by the same release)."""
        api = _ALIAS_API[resource_type]
        retry_operation(
            getattr(self.client, api["delete"]),
            operation_name=api["delete"],
            InstanceId=self.instance_id,
            AliasId=alias_id,
            **{api["id"]: resource_id},
        )
