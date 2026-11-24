# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Resource Loaders for Contact Flow Importer

``ResourceLoadersMixin`` builds the target instance's Name -> {id, arn} maps
from the Connect ``List*`` APIs. These maps are resolution step 1: a
placeholder carries the *name* of a resource in the source environment and the
same name identifies the resource in the target.

Each loader is a short, deliberately near-identical paginate-and-map: one per
Connect resource type, so a missing IAM permission or an SDK gap degrades
exactly one resource type instead of the whole import. Maps are loaded lazily
(a flow typically references 3-5 of 14 types) and cached on the resolver for
the lifetime of the invocation.

Expects the host class to provide ``self.connect`` (``ConnectClient``),
``self.region`` and ``self._maps``.
"""

import logging
from typing import Any, Dict, List, Optional

from botocore.exceptions import ClientError

from retry_utils import retry_operation

logger = logging.getLogger(__name__)

_ALL_FLOW_TYPES = [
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


class ResourceLoadersMixin:
    """Lazy Name -> {id, arn} maps for every Connect resource type the importer resolves."""

    # ------------------------------------------------------------------ helpers
    def _retry_api_call(self, method_name: str, result_key: Optional[str] = None, **kwargs: Any) -> Any:
        """Call a Connect API with retry; with ``result_key`` collect every page.

        Failures are logged and degrade to an empty list: an unlistable type
        (missing ``connect:List*`` permission, API not in the bundled SDK)
        must not abort the import - placeholders of that type fall through to
        overrides and dummies, which are reported.
        """
        client = self.connect.client
        method = getattr(client, method_name, None)
        if method is None:
            logger.warning("Connect SDK has no %s; %s cannot be resolved live", method_name, result_key)
            return [] if result_key else {}
        if not result_key:
            return retry_operation(method, operation_name=method_name, **kwargs)
        items: List[Dict[str, Any]] = []
        token: Optional[str] = None
        try:
            while True:
                call_kwargs = dict(kwargs)
                if token:
                    call_kwargs["NextToken"] = token
                page = retry_operation(method, operation_name=method_name, **call_kwargs)
                items.extend(page.get(result_key, []) or [])
                token = page.get("NextToken")
                if not token:
                    return items
        except ClientError as exc:
            code = (exc.response.get("Error") or {}).get("Code", "")
            logger.warning("%s failed (%s); %s resolution degraded to overrides/dummies", method_name, code, result_key)
            self._load_failures[method_name] = code or str(exc)
            return items

    def _get_account_id(self) -> str:
        """Target AWS account ID (cached).

        Taken from the instance ARN (DescribeInstance) because that is the
        account that owns every Connect ARN we build; STS is the fallback when
        DescribeInstance is not permitted. Never raises - dummy ARNs still need
        an account segment.
        """
        if getattr(self, "_account_id", None):
            return self._account_id
        account = ""
        try:
            instance = self._retry_api_call("describe_instance", InstanceId=self.connect.instance_id) or {}
            arn = (instance.get("Instance") or {}).get("Arn") or ""
            account = arn.split(":")[4] if arn.count(":") >= 5 else ""
        except Exception as exc:  # noqa: BLE001 - fall back to STS
            logger.debug("DescribeInstance unavailable for account lookup: %s", exc)
        if not account:
            try:
                import boto3

                account = boto3.client("sts", region_name=self.region).get_caller_identity()["Account"]
            except Exception as exc:  # noqa: BLE001 - last resort below
                logger.warning("Could not determine target account ID: %s", exc)
                account = "000000000000"
        self._account_id = account
        return account

    def _get_instance_arn(self) -> str:
        """ARN of the target instance - the prefix of every instance-scoped resource ARN."""
        return f"arn:aws:connect:{self.region}:{self._get_account_id()}:instance/{self.connect.instance_id}"

    def _view_arn_by_name(self, name: str) -> Optional[str]:
        """Customer-managed view ARN by name (no qualifier), or None."""
        entry = self._load_connect_views().get(name)
        if entry is None:
            folded = {k.lower(): v for k, v in self._load_connect_views().items()}
            entry = folded.get((name or "").lower())
        return entry["arn"] if entry else None

    # ------------------------------------------------------------------ loaders
    def _load_connect_flows(self) -> Dict[str, Dict[str, Any]]:
        """Flows of ALL 10 ContactFlowTypes (the API default hides 9 of them).

        Flow names are unique per TYPE, not per instance: ``FL-Hold`` can exist
        as both ``CUSTOMER_HOLD`` and ``AGENT_HOLD``. Each entry therefore
        keeps ``by_type`` so a hook or transfer can pick the flow of the type
        it requires; the top-level ``id``/``arn`` is the ``CONTACT_FLOW``
        variant when present (what ``TransferToFlow`` needs).
        """
        if "contact_flow" not in self._maps:
            table: Dict[str, Dict[str, Any]] = {}
            for item in self._retry_api_call(
                "list_contact_flows",
                "ContactFlowSummaryList",
                InstanceId=self.connect.instance_id,
                ContactFlowTypes=list(_ALL_FLOW_TYPES),
            ):
                if not item.get("Name") or item.get("ContactFlowState") == "ARCHIVED":
                    continue
                variant = {"id": item.get("Id"), "arn": item.get("Arn"), "type": item.get("ContactFlowType")}
                entry = table.setdefault(item["Name"], dict(variant, by_type={}))
                entry["by_type"][variant["type"]] = variant
                if variant["type"] == "CONTACT_FLOW":
                    entry.update(variant)
            self._maps["contact_flow"] = table
            logger.info("Loaded %s target contact flow(s)", len(table))
        return self._maps["contact_flow"]

    def _load_connect_modules(self) -> Dict[str, Dict[str, Any]]:
        """ACTIVE flow modules; archived modules cannot be invoked."""
        if "contact_flow_module" not in self._maps:
            table = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_contact_flow_modules",
                    "ContactFlowModulesSummaryList",
                    InstanceId=self.connect.instance_id,
                    ContactFlowModuleState="ACTIVE",
                )
                if item.get("Name")
            }
            self._maps["contact_flow_module"] = table
            logger.info("Loaded %s target module(s)", len(table))
        return self._maps["contact_flow_module"]

    def _load_connect_queues(self) -> Dict[str, Dict[str, Any]]:
        """STANDARD queues only - agent queues are per user and never referenced by name."""
        if "queue" not in self._maps:
            self._maps["queue"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_queues", "QueueSummaryList", InstanceId=self.connect.instance_id, QueueTypes=["STANDARD"]
                )
                if item.get("Name")
            }
        return self._maps["queue"]

    def _load_connect_prompts(self) -> Dict[str, Dict[str, Any]]:
        """Prompts by name (audio prompts are uploaded per environment by IaC)."""
        if "prompt" not in self._maps:
            self._maps["prompt"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_prompts", "PromptSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["prompt"]

    def _load_connect_views(self) -> Dict[str, Dict[str, Any]]:
        """Customer-managed views; AWS-managed view ARNs are rebuilt, not looked up."""
        if "view" not in self._maps:
            self._maps["view"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_views", "ViewsSummaryList", InstanceId=self.connect.instance_id, Type="CUSTOMER_MANAGED"
                )
                if item.get("Name")
            }
        return self._maps["view"]

    def _load_connect_lambda_functions(self) -> Dict[str, Dict[str, Any]]:
        """Lambda functions ASSOCIATED with the target instance, keyed by function name.

        A flow can only invoke an associated function, so this - not the
        Lambda service listing - is the authoritative set. Qualified ARNs are
        indexed under both ``name`` and ``name:qualifier``.
        """
        if "lambda" not in self._maps:
            table: Dict[str, Dict[str, Any]] = {}
            for arn in self._retry_api_call(
                "list_lambda_functions", "LambdaFunctions", InstanceId=self.connect.instance_id
            ):
                if not isinstance(arn, str) or ":function:" not in arn:
                    continue
                tail = arn.split(":function:", 1)[1]
                table.setdefault(tail, {"id": tail, "arn": arn})
                table.setdefault(tail.split(":", 1)[0], {"id": tail, "arn": arn})
            self._maps["lambda"] = table
        return self._maps["lambda"]

    def _load_connect_hours_of_operation(self) -> Dict[str, Dict[str, Any]]:
        """Hours of operation by name."""
        if "hours_of_operation" not in self._maps:
            self._maps["hours_of_operation"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_hours_of_operations", "HoursOfOperationSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["hours_of_operation"]

    def _load_connect_routing_profiles(self) -> Dict[str, Dict[str, Any]]:
        """Routing profiles by name."""
        if "routing_profile" not in self._maps:
            self._maps["routing_profile"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_routing_profiles", "RoutingProfileSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["routing_profile"]

    def _load_connect_quick_connects(self) -> Dict[str, Dict[str, Any]]:
        """Quick connects (``transfer-destination`` ARNs) by name."""
        if "quick_connect" not in self._maps:
            self._maps["quick_connect"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_quick_connects", "QuickConnectSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["quick_connect"]

    def _load_connect_phone_numbers(self) -> Dict[str, Dict[str, Any]]:
        """Claimed numbers keyed by E.164 number - the only stable cross-env key.

        ListPhoneNumbersV2 is scoped by ``InstanceId`` (not an instance path),
        and its items use ``PhoneNumberId``/``PhoneNumberArn``.
        """
        if "phone_number" not in self._maps:
            self._maps["phone_number"] = {
                item["PhoneNumber"]: {"id": item.get("PhoneNumberId"), "arn": item.get("PhoneNumberArn")}
                for item in self._retry_api_call(
                    "list_phone_numbers_v2", "ListPhoneNumbersSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("PhoneNumber")
            }
        return self._maps["phone_number"]

    def _load_connect_agent_statuses(self) -> Dict[str, Dict[str, Any]]:
        """Agent statuses (``agent-state`` ARNs) by name."""
        if "agent_status" not in self._maps:
            self._maps["agent_status"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_agent_statuses", "AgentStatusSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["agent_status"]

    def _load_connect_task_templates(self) -> Dict[str, Dict[str, Any]]:
        """Task templates by name (ACTIVE and INACTIVE - both can be referenced)."""
        if "task_template" not in self._maps:
            self._maps["task_template"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_task_templates", "TaskTemplates", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
        return self._maps["task_template"]

    def _load_connect_data_tables(self) -> Dict[str, Dict[str, Any]]:
        """Data Tables by name; ``id`` is the bare DataTableId flows reference."""
        if "data_table" not in self._maps:
            self._maps["data_table"] = {
                item["Name"]: {"id": item.get("Id"), "arn": item.get("Arn")}
                for item in self._retry_api_call(
                    "list_data_tables", "DataTableSummaryList", InstanceId=self.connect.instance_id
                )
                if item.get("Name")
            }
            logger.info("Loaded %s target Data Table(s)", len(self._maps["data_table"]))
        return self._maps["data_table"]

    def _load_connect_lex_bots(self) -> Dict[str, Dict[str, Any]]:
        """Lex V2 bot aliases associated with the instance, keyed ``BOT_ID/ALIAS_ID``.

        The exporter encodes the pair because a bot exposes several aliases;
        the alias is what a flow invokes. Bot *names* are also indexed (``name``
        key on each entry) for override-free resolution when IDs differ.
        """
        if "lex_bot_alias" not in self._maps:
            table: Dict[str, Dict[str, Any]] = {}
            for item in self._retry_api_call(
                "list_bots", "LexBots", InstanceId=self.connect.instance_id, LexVersion="V2"
            ):
                alias_arn = ((item.get("LexV2Bot") or {}).get("AliasArn")) or ""
                if "bot-alias/" not in alias_arn:
                    continue
                key = alias_arn.split("bot-alias/", 1)[1]
                table[key] = {"id": key, "arn": alias_arn, "name": (item.get("LexBot") or {}).get("Name")}
            self._maps["lex_bot_alias"] = table
        return self._maps["lex_bot_alias"]
