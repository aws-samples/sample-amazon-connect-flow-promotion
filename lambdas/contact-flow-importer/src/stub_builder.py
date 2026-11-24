# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Stub Builder for Contact Flow Importer

``StubBuilderMixin`` builds AND creates the minimal, valid resources used in
phase 1 of the two-phase import. Flows reference each other
cyclically - a main flow transfers to a queue flow whose hold flow transfers
back - so no import order can satisfy every reference. Creating a *stub*
(correct name and type, one terminal block) for every resource that does not
yet exist makes every ARN resolvable; phase 2 then overwrites each stub with
its real content.

A stub must be accepted by Connect's validator for its type:

* inbound / queue / transfer / campaign flows end with ``DisconnectParticipant``;
* whisper and hold flows run *inside* another contact's leg and must hand
  control back with ``EndFlowExecution``;
* modules end with ``EndFlowModuleExecution`` and carry the module's real
  Settings (or an interface-only schema) so invoking flows validate;
* views use ``{"Version": "2021-09-10", "Actions": [...], "Template": {}}``.

Every stub carries a marker in ``Metadata.description`` and a provenance
description, so ``is_stub_content`` and an operator in the console can tell a
stub that phase 2 never overwrote - live in the target but doing nothing,
which is worse than missing because nothing alarms.

Responsibilities:
  - _autocreate_contact_flow_stub         : create a flow stub of the document's real type
  - _autocreate_contact_flow_module_stub  : create a module stub (with Settings)
  - _autocreate_view_stub                 : create a view stub (with action names)
  - _call_create_api                      : the one place Create* is called for stubs
  - _handle_duplicate_flow                : type-scoped re-lookup on a duplicate
  - _build_flow_arn / _build_provenance_description : identity and audit text
"""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from botocore.exceptions import ClientError

from utils.errors import FlowValidationError

logger = logging.getLogger(__name__)

#: Terminal block accepted by each ContactFlowType (all 10 types).
_TERMINAL_ACTION_BY_TYPE: Dict[str, str] = {
    "CONTACT_FLOW": "DisconnectParticipant",
    "CUSTOMER_QUEUE": "DisconnectParticipant",
    "CUSTOMER_HOLD": "EndFlowExecution",
    "CUSTOMER_WHISPER": "EndFlowExecution",
    "AGENT_HOLD": "EndFlowExecution",
    "AGENT_WHISPER": "EndFlowExecution",
    "OUTBOUND_WHISPER": "EndFlowExecution",
    "AGENT_TRANSFER": "DisconnectParticipant",
    "QUEUE_TRANSFER": "DisconnectParticipant",
    "CAMPAIGN": "DisconnectParticipant",
}
_MODULE_TERMINAL_ACTION = "EndFlowModuleExecution"
_STUB_NAMESPACE = uuid.UUID("6f1c7a52-2b8e-4e0e-9a4b-3c2d1e0f9a8b")
_STUB_MARKER = "contact-flow-importer:phase1-stub"
_FLOW_VERSION = "2019-10-30"
_VIEW_VERSION = "2021-09-10"
_ENTRY_POSITION = {"x": 40, "y": 40}
_ACTION_POSITION = {"x": 240, "y": 40}
#: Connect name limits: flows/modules 127 chars, views 512.
_NAME_LIMITS = {"contact_flow": 127, "contact_flow_module": 127, "view": 512}
_NAME_FORBIDDEN = re.compile(r"[\x00-\x1f]")
_DESCRIPTION_MAX = 250


class StubBuilderMixin:
    """Builds and creates minimal, type-correct stub resources for phase 1."""

    # ------------------------------------------------------------------ stub content
    def _build_contact_flow_stub(self, name: str, flow_type: str) -> Dict[str, Any]:
        """Single terminal block valid for ``flow_type``.

        The terminal block depends on where the flow runs: inbound, queue
        transfer, agent transfer and campaign flows own the contact and may
        ``DisconnectParticipant``; whisper and hold flows run inside another
        contact's leg and must return with ``EndFlowExecution`` (the validator
        rejects a disconnect there). Unknown types fall back to
        ``DisconnectParticipant`` with a warning.

        The action ID is deterministic (uuid5 of type *and* name): re-creating
        a stub after a failed run is then a no-op diff, and two stubs never
        share an Identifier. UI hints (``Metadata.type``) are seeded by the
        caller - without them the console treats the flow as ``agentTransfer``.
        """
        terminal = _TERMINAL_ACTION_BY_TYPE.get(flow_type)
        if terminal is None:
            logger.warning("Unknown ContactFlowType %s for stub %s; using DisconnectParticipant", flow_type, name)
            terminal = "DisconnectParticipant"
        action_id = str(uuid.uuid5(_STUB_NAMESPACE, f"flow:{flow_type}:{name}"))
        return {
            "Version": _FLOW_VERSION,
            "StartAction": action_id,
            "Metadata": {
                "entryPointPosition": dict(_ENTRY_POSITION),
                "ActionMetadata": {action_id: {"position": dict(_ACTION_POSITION)}},
                "name": name,
                "description": _STUB_MARKER,
            },
            "Actions": [{"Identifier": action_id, "Type": terminal, "Parameters": {}, "Transitions": {}}],
        }

    def _build_module_stub(self, name: str) -> Dict[str, Any]:
        """Module stub whose only block ends module execution.

        ``EndFlowModuleExecution`` is the only terminal a module accepts;
        ``DisconnectParticipant`` inside a module is rejected by the
        validator. The stub's interface comes from Settings, not content.
        """
        action_id = str(uuid.uuid5(_STUB_NAMESPACE, f"module:{name}"))
        return {
            "Version": _FLOW_VERSION,
            "StartAction": action_id,
            "Metadata": {
                "entryPointPosition": dict(_ENTRY_POSITION),
                "ActionMetadata": {action_id: {"position": dict(_ACTION_POSITION)}},
                "name": name,
                "description": _STUB_MARKER,
            },
            "Actions": [
                {"Identifier": action_id, "Type": _MODULE_TERMINAL_ACTION, "Parameters": {}, "Transitions": {}}
            ],
        }

    @staticmethod
    def _build_view_stub(actions: Optional[List[str]] = None) -> Dict[str, Any]:
        """View stub ``{"Version": "2021-09-10", "Actions": [...], "Template": {}}``.

        ``Actions`` are the action NAMES the real view exposes (e.g.
        ``Submit``, ``Cancel``). A flow's ``ShowView`` block branches on those
        names; a stub that exposes none can make the invoking flow fail
        validation in phase 2 even though the view itself imports fine later.
        The template stays empty - it is the part that carries references.
        """
        names = sorted({a for a in actions or [] if isinstance(a, str) and a.strip()})
        return {"Version": _VIEW_VERSION, "Actions": names, "Template": {}}

    def _build_stub_for_document(self, document: Dict[str, Any]) -> Dict[str, Any]:
        """Stub payload for one export document: ``{"content", "settings", "external"}``.

        Validates the name first (Connect limits names to 127 characters,
        views 512, and rejects surrounding whitespace / control characters -
        failing here names the resource instead of an opaque
        ``InvalidParameterException``). Modules get their real resolved
        Settings, or - when those reference something that does not exist
        yet - an interface-only schema (input / output / transition names and
        types): invoking flows are validated against exactly that interface.
        A stub never contains placeholders, which is what makes phase 1
        order-independent.
        """
        resource_type = document["resource_type"]
        name = document["resource_name"] or ""
        if not name.strip():
            raise FlowValidationError(f"{resource_type}: empty resource name - cannot create a stub")
        if name != name.strip():
            raise FlowValidationError(f"{resource_type} {name!r}: leading/trailing whitespace in name")
        limit = _NAME_LIMITS.get(resource_type, 127)
        if len(name) > limit:
            raise FlowValidationError(f"{resource_type} {name[:40]}...: name exceeds {limit} characters")
        if _NAME_FORBIDDEN.search(name):
            raise FlowValidationError(f"{resource_type} {name!r}: control characters in name")
        payload: Dict[str, Any] = {"content": None, "settings": None, "external": None}
        if resource_type == "contact_flow":
            payload["content"] = self._build_contact_flow_stub(name, document.get("type") or "CONTACT_FLOW")
            return payload
        if resource_type == "view":
            payload["content"] = self._build_view_stub((document.get("content") or {}).get("Actions"))
            return payload
        payload["content"] = self._build_module_stub(name)
        try:
            payload["settings"], _ = self._prepare_module_payload(document)
        except Exception as exc:  # noqa: BLE001 - phase 2 surfaces the real error
            settings = document.get("module_settings")
            if isinstance(settings, str):
                try:
                    settings = json.loads(settings) if settings.strip() else None
                except ValueError:
                    settings = None
            interface: Dict[str, Any] = {}
            if isinstance(settings, dict):
                for section in ("InputParameters", "OutputParameters"):
                    entries = [
                        {k: v for k, v in e.items() if k in ("Name", "DisplayName", "Type", "Required")}
                        for e in settings.get(section) or []
                        if isinstance(e, dict) and (e.get("Name") or e.get("DisplayName"))
                    ]
                    if entries:
                        interface[section] = entries
                transitions = [
                    {k: v for k, v in t.items() if k in ("DisplayName", "ReferenceName")}
                    for t in settings.get("Transitions") or []
                    if isinstance(t, dict) and (t.get("DisplayName") or t.get("ReferenceName"))
                ]
                if transitions:
                    interface["Transitions"] = transitions
            payload["settings"] = json.dumps(interface) if interface else None
            logger.warning(
                "Module %s stub uses %s (full Settings invalid: %s)",
                name,
                "an interface-only Settings schema" if interface else "no Settings",
                exc,
            )
        try:
            payload["external"] = self._prepare_external_invocation(
                document.get("external_invocation_configuration"), name
            )
        except Exception as exc:  # noqa: BLE001 - phase 2 surfaces it
            logger.warning("Module %s stub created without ExternalInvocationConfiguration: %s", name, exc)
        return payload

    @staticmethod
    def is_stub_content(content: Any) -> bool:
        """True when ``content`` (dict or JSON string) is still a phase-1 stub.

        The marker decides; the single-terminal-block shape is checked too so
        a real flow that happens to carry the marker text is not misreported.
        """
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                return False
        if not isinstance(content, dict):
            return False
        metadata = content.get("Metadata")
        if not (isinstance(metadata, dict) and metadata.get("description") == _STUB_MARKER):
            return False
        actions = [a for a in content.get("Actions") or [] if isinstance(a, dict)]
        terminals = set(_TERMINAL_ACTION_BY_TYPE.values()) | {_MODULE_TERMINAL_ACTION}
        return len(actions) <= 1 and all(a.get("Type") in terminals for a in actions)

    # ------------------------------------------------------------------ identity / provenance
    def _build_flow_arn(self, flow_id: str) -> str:
        """``arn:aws:connect:{region}:{acct}:instance/{iid}/contact-flow/{flow_id}``.

        Used when a create response (or a test double) carries only the ID -
        the ARN is still needed to make the stub resolvable by name.
        """
        return f"{self._get_instance_arn()}/contact-flow/{flow_id}"

    def _build_provenance_description(self, document: Dict[str, Any]) -> str:
        """Description for a stub: where it came from and that its content is pending.

        Visible in the console's flow list, so an operator who finds a stub
        left behind by a failed run knows which export and run created it.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        source = document.get("source") or "unknown source"
        text = (
            f"Stub created by contact-flow-importer ({self.source_env} -> {self.target_env}, {stamp}) "
            f"from {source}; real content pending"
        )
        return text[:_DESCRIPTION_MAX]

    # ------------------------------------------------------------------ creation
    def _call_create_api(self, document: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        """The one place a stub's Create* call is made (flow / module / view).

        Flows are created with the document's SPECIFIC ContactFlowType - an
        ``AGENT_HOLD`` stub created as ``CONTACT_FLOW`` could never be
        updated with the real content.
        """
        name, rtype = document["resource_name"], document["resource_type"]
        description = self._build_provenance_description(document)
        if rtype == "contact_flow":
            return self.connect.create_flow(
                name, document.get("type") or "CONTACT_FLOW", payload["content"], description
            )
        if rtype == "contact_flow_module":
            return self.connect.create_module(
                name,
                description,
                payload["content"],
                settings=payload.get("settings"),
                external_invocation_configuration=payload.get("external"),
            )
        content = dict(payload["content"])
        template = content.get("Template", {})
        write_shape = {
            "Template": template if isinstance(template, str) else json.dumps(template),
            "Actions": [a for a in content.get("Actions") or [] if isinstance(a, str)],
        }
        return self.connect.create_view(name, description, write_shape)

    def _handle_duplicate_flow(self, document: Dict[str, Any], outcome: Any) -> Dict[str, Any]:
        """Resolve a duplicate on stub creation by a TYPE-SCOPED re-lookup.

        ``outcome`` is either a ``DuplicateResourceException`` or the summary
        ``ConnectClient`` returns when it already re-found the resource
        (``Duplicate: True``). The name lookup missed, so the correct response
        is to re-check with the right ``ContactFlowTypes`` - never to retry
        the create. A same-named flow of ANOTHER type can never take this
        content, so that is a validation error naming both types.
        """
        name, rtype = document["resource_name"], document["resource_type"]
        if isinstance(outcome, dict) and outcome.get("Id"):
            logger.info("Stub for %s %s already exists (%s); not recreated", rtype, name, outcome.get("Id"))
            return outcome
        if not (
            isinstance(outcome, ClientError)
            and (outcome.response.get("Error") or {}).get("Code") == "DuplicateResourceException"
        ):
            raise outcome
        if rtype == "contact_flow":
            self.connect._flow_cache.clear()
            existing = self.connect.get_flow_by_name(name, document.get("type"))
            if existing:
                return dict(existing, Duplicate=True)
            other = self.connect.get_flow_by_name(name)
            if other:
                raise FlowValidationError(
                    f"{name}: exists in target as {other.get('ContactFlowType')}, export is {document.get('type')}"
                ) from outcome
        elif rtype == "contact_flow_module":
            self.connect._listed.pop("module", None)
            existing = self.connect.get_module_by_name(name)
            if existing:
                return dict(existing, Duplicate=True)
        else:
            self.connect._listed.pop("view", None)
            existing = self.connect.get_view_by_name(name)
            if existing:
                return dict(existing, Duplicate=True)
        raise outcome

    def _autocreate_contact_flow_stub(
        self, document: Dict[str, Any], pass_num: int = 1, content: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Create a stub flow of the document's SPECIFIC type unless one exists.

        The lookup passes the real ContactFlowType so an ``AGENT_HOLD`` stub is
        never skipped because a same-named ``CONTACT_FLOW`` exists (that case
        is reported, and a separate stub of the right type is created).
        ``content`` lets the caller supply a stub with UI hints already seeded.
        """
        name, flow_type = document["resource_name"], document.get("type") or "CONTACT_FLOW"
        existing = self.connect.get_flow_by_name(name, flow_type)
        status = "exists"
        if existing is None:
            other_types = sorted(((self._load_connect_flows().get(name) or {}).get("by_type") or {}).keys())
            if other_types:
                message = f"flow {name!r} exists in target as {other_types}; creating a separate {flow_type} stub"
                logger.warning(message)
                self._report.setdefault("warnings", []).append(message)
            payload = self._build_stub_for_document(document)
            if content is not None:
                payload["content"] = content
            try:
                existing = self._call_create_api(document, payload)
            except ClientError as exc:
                existing = self._handle_duplicate_flow(document, exc)
            if existing.get("Duplicate"):
                existing = self._handle_duplicate_flow(document, existing)
            else:
                status = "stub_created"
        arn = existing.get("Arn") or self._build_flow_arn(existing.get("Id"))
        self.register_created_resource("contact_flow", name, existing.get("Id"), arn, flow_type)
        self._record_stub("contact_flow", name, existing.get("Id"), status, pass_num)
        return {"status": status, "id": existing.get("Id"), "arn": arn}

    def _autocreate_contact_flow_module_stub(self, document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
        """Create a stub module (real Settings, or the interface-only schema) unless one exists."""
        name = document["resource_name"]
        existing = self.connect.get_module_by_name(name)
        status = "exists"
        if existing is None:
            try:
                existing = self._call_create_api(document, self._build_stub_for_document(document))
            except ClientError as exc:
                existing = self._handle_duplicate_flow(document, exc)
            status = "exists" if existing.get("Duplicate") else "stub_created"
        self.register_created_resource("contact_flow_module", name, existing.get("Id"), existing.get("Arn"))
        self._record_stub("contact_flow_module", name, existing.get("Id"), status, pass_num)
        return {"status": status, "id": existing.get("Id"), "arn": existing.get("Arn")}

    def _autocreate_view_stub(self, document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
        """Create a stub view exposing the real view's action names unless one exists."""
        name = document["resource_name"]
        existing = self.connect.get_view_by_name(name)
        status = "exists"
        if existing is None:
            try:
                existing = self._call_create_api(document, self._build_stub_for_document(document))
            except ClientError as exc:
                existing = self._handle_duplicate_flow(document, exc)
            status = "exists" if existing.get("Duplicate") else "stub_created"
        self.register_created_resource("view", name, existing.get("Id"), existing.get("Arn"))
        self._record_stub("view", name, existing.get("Id"), status, pass_num)
        return {"status": status, "id": existing.get("Id"), "arn": existing.get("Arn")}

    # ------------------------------------------------------------------ bookkeeping
    def _record_stub(
        self, resource_type: str, name: str, resource_id: Optional[str], status: str, pass_num: int = 1
    ) -> None:
        """Remember a stub created (or found) in phase 1 for the final status report.

        ``status`` is ``stub_created`` or ``exists``; only created stubs can be
        left behind if phase 2 fails. A resource recorded twice keeps its
        first entry - the one that created the stub.
        """
        if any(s["resource_type"] == resource_type and s["resource_name"] == name for s in self._stubs):
            return
        self._stubs.append(
            {
                "resource_type": resource_type,
                "resource_name": name,
                "id": resource_id,
                "status": status,
                "pass": pass_num,
            }
        )
        if status == "stub_created":
            logger.info("Stub created (pass %d): %s %s (%s)", pass_num, resource_type, name, resource_id)
        else:
            logger.debug("Stub not needed (pass %d): %s %s already exists", pass_num, resource_type, name)

    def _stub_summary(self, imported: List[str]) -> List[Dict[str, Any]]:
        """Stubs created in this run whose real content was never imported.

        ``imported`` lists ``resource_type:name`` keys phase 2 updated. Each
        leftover is logged at WARNING: it exists in the target with stub
        content and will misroute contacts if published to a phone number.
        Leftovers are NOT deleted automatically - another flow may already
        reference the stub, and deleting it would break that flow instead.
        """
        done = set(imported)
        leftovers = [
            s
            for s in self._stubs
            if s["status"] == "stub_created" and f"{s['resource_type']}:{s['resource_name']}" not in done
        ]
        for stub in leftovers:
            logger.warning(
                "Resource left as stub: %s %s (%s) - re-run the import once its dependencies exist, "
                "or archive it in the console if it is no longer wanted",
                stub["resource_type"],
                stub["resource_name"],
                stub["id"],
            )
        if leftovers:
            logger.warning("%s resource(s) left as stubs in instance %s", len(leftovers), self.instance_id)
        return leftovers
