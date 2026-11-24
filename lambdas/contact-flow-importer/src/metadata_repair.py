# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Metadata Repair for Contact Flow Importer

``Content.Metadata.ActionMetadata`` is a tree parallel to ``Actions`` that the
Connect flow designer uses for display: ``{"id": <arn>, "text": <name>}`` refs,
``parameters.<Param>.displayName`` labels, ``promptName``,
``contactFlowModuleName`` and friends. Connect never validates it, so a flow
whose metadata still points at source resources imports fine - and then
renders with foreign names (or "resource not found") in the console.

``MetadataRepairMixin`` repairs in BOTH directions, driven by per-block rules
(``_REPAIR_RULES``: action parameter path <-> metadata path <-> token):

* **metadata from actions** - placeholder refs in the metadata tree are
  resolved to the same value as their action (``_repair_dict_children`` /
  ``_repair_scalar``; views get ``:$LATEST``, modules a bare ID) and every
  display label is set to the TARGET resource's name;
* **actions from metadata** - an action parameter that is still a raw source
  reference (bare UUID, other-instance ARN, recorded dummy) is re-pointed by
  the NAME the metadata recorded for it (``_repair_block_refs_from_metadata``).
  For legacy exports this label is often the only portable name left.

Expects the host to provide ``_parse_placeholder``, ``_resolve_placeholder``,
``_target_display_name``, ``_lookup_live``, ``_resolve_override``,
``_format_resolved``, ``_source_name_for_id`` and ``_recover_raw_name``.

Responsibilities:
  - _repair_block_refs_from_metadata : entry point - repair one document's metadata and raw block refs
  - _apply_repair_to_action          : all repairs for one action + its metadata entry
  - _apply_metadata_repair_rule      : one (param path, metadata path, token) rule, both directions
  - _repair_dict_children / _repair_scalar : placeholder refs and labels inside a metadata subtree
  - _read_path / _write_path         : dotted-path access into actions and metadata
  - _is_repair_candidate             : is a parameter value still a raw source reference?
  - _resolve_resource_name           : target value for a resource NAME (live / override only)
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_LATEST = ":$LATEST"
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_BARE_UUID_RE = re.compile(r"^(" + _UUID + r")(?::[^\s\"]*)?$")
_CONNECT_ARN_RE = re.compile(
    r"^arn:aws[a-z-]{0,10}:connect:[a-z0-9-]+:\d{12}:instance/(" + _UUID + r")/[a-z-]+/(" + _UUID + r")"
)
_PLACEHOLDER_FULL = re.compile(r"^(\$\{[A-Za-z0-9_]+\})((?::[^\s\"]*)?)$")
#: Keys the console renders as a resource's label.
_DISPLAY_KEYS = ("displayName", "text", "name", "label")
#: Keys that hold the reference itself.
_REF_KEYS = ("id", "Id", "arn", "Arn", "value", "resourceId")
#: Tokens whose metadata ref must carry ``:$LATEST`` (view refs in ShowView / hooks).
_LATEST_TOKENS = ("view",)

#: action Type -> [(action parameter path, metadata path, token)]. The
#: metadata path is where the designer records the resource's NAME.
_REPAIR_RULES: Dict[str, List[Tuple[str, str, str]]] = {
    "UpdateContactTargetQueue": [
        ("Parameters.QueueId", "parameters.QueueId.displayName", "queue"),
        ("Parameters.QueueId", "queue.text", "queue"),
    ],
    "TransferContactToQueue": [("Parameters.QueueId", "parameters.QueueId.displayName", "queue")],
    "MessageParticipant": [
        ("Parameters.PromptId", "promptName", "prompt"),
        ("Parameters.PromptId", "parameters.PromptId.displayName", "prompt"),
    ],
    "GetParticipantInput": [
        ("Parameters.PromptId", "promptName", "prompt"),
        ("Parameters.PromptId", "parameters.PromptId.displayName", "prompt"),
    ],
    "MessageParticipantIteratively": [("Parameters.PromptId", "promptName", "prompt")],
    "InvokeFlowModule": [
        ("Parameters.FlowModuleId", "contactFlowModuleName", "contact_flow_module"),
        ("Parameters.FlowModuleId", "parameters.FlowModuleId.displayName", "contact_flow_module"),
    ],
    "TransferToFlow": [
        ("Parameters.ContactFlowId", "ContactFlow.text", "contact_flow"),
        ("Parameters.ContactFlowId", "parameters.ContactFlowId.displayName", "contact_flow"),
    ],
    "CheckHoursOfOperation": [
        ("Parameters.HoursOfOperationId", "parameters.HoursOfOperationId.displayName", "hours_of_operation"),
        ("Parameters.HoursOfOperationId", "Hours.text", "hours_of_operation"),
    ],
    "InvokeLambdaFunction": [("Parameters.LambdaFunctionARN", "parameters.LambdaFunctionARN.displayName", "lambda")],
    "ShowView": [("Parameters.ViewResource.Id", "parameters.ViewResource.displayName", "view")],
}
#: Typed parameters repaired in ANY block (``parameters.<P>.displayName``).
_GENERIC_PARAM_TOKENS: Dict[str, str] = {
    "QueueId": "queue",
    "PromptId": "prompt",
    "HoursOfOperationId": "hours_of_operation",
    "RoutingProfileId": "routing_profile",
    "AgentId": "user",
    "QuickConnectId": "quick_connect",
    "TaskTemplateId": "task_template",
    "AgentStatusId": "agent_status",
}


@dataclass
class _RepairContext:
    """State for one metadata repair over one document.

    ``replacements`` (placeholder -> value) comes from the Actions pass so a
    metadata ref always gets the SAME target value as its action; resolving
    it independently could pick a different dummy. ``param_names`` maps
    ``action_id -> {parameter: target display name}``.
    """

    content: Dict[str, Any]
    replacements: Dict[str, str] = field(default_factory=dict)
    param_names: Dict[str, Dict[str, str]] = field(default_factory=dict)
    repaired: int = 0
    renamed: int = 0
    blocks_repaired: int = 0
    unresolved: List[str] = field(default_factory=list)


class MetadataRepairMixin:
    """Rule-driven repair between ``Actions`` and the ActionMetadata tree."""

    # ------------------------------------------------------------------ paths
    @staticmethod
    def _read_path(node: Any, path: str) -> Any:
        """Value at dotted ``path`` (``"Parameters.ViewResource.Id"``), or None when absent."""
        current = node
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
        return current

    @staticmethod
    def _write_path(node: Dict[str, Any], path: str, value: Any) -> None:
        """Set dotted ``path`` to ``value``, creating intermediate dicts (never replacing non-dicts)."""
        parts = path.split(".")
        current = node
        for part in parts[:-1]:
            child = current.get(part)
            if not isinstance(child, dict):
                child = {}
                current[part] = child
            current = child
        current[parts[-1]] = value

    # ------------------------------------------------------------------ classification
    def _is_repair_candidate(self, value: Any, token: str) -> bool:
        """True when an action parameter is still a raw SOURCE reference worth repairing.

        Candidates: a bare UUID that is not a resource of ``token`` in the
        target, a Connect ARN of another instance, or a value the resolver
        recorded as a dummy. Placeholders, target ARNs and dynamic
        ``$.Attributes`` paths are never touched.
        """
        if not isinstance(value, str) or not value or value.startswith(("${", "$.")):
            return False
        if any(d.get("value") == value.split(_LATEST, 1)[0] for d in self._report.get("dummies", [])):
            return True
        arn = _CONNECT_ARN_RE.match(value)
        if arn:
            return arn.group(1).lower() != self.instance_id.lower()
        bare = _BARE_UUID_RE.match(value)
        if not bare or token in ("lambda", "view"):
            return False
        target_ids = {(e.get("id") or "").lower() for e in self._map_for(token).values()}
        return bare.group(1).lower() not in target_ids

    def _resolve_resource_name(self, token: str, name: str, ctx: Dict[str, Any]) -> Optional[str]:
        """Target value for a resource NAME recorded in metadata - live or override only.

        Deliberately never produces a dummy: replacing one raw reference by a
        fabricated one would only hide the gap the import report shows.
        """
        if not name or not isinstance(name, str) or _BARE_UUID_RE.match(name):
            return None
        if token == "contact_flow_module":
            module_id = self._target_module_id(name)
            return self._format_resolved(token, module_id, ctx) if module_id else None
        entry = self._lookup_live(token, name)
        value = (entry or {}).get("arn") or (entry or {}).get("id")
        if not value:
            value = self._resolve_override(token, name)
        return self._format_resolved(token, value, ctx) if value else None

    # ------------------------------------------------------------------ metadata side
    def _repair_scalar(self, node: Dict[str, Any], key: str, ctx: _RepairContext) -> bool:
        """Repair ``node[key]`` when it is a placeholder; returns True when changed.

        Ref keys (``id``, ``arn``...) get the resolved VALUE - with ``:$LATEST``
        exactly once for views and a bare ID for modules; an explicit source
        qualifier wins. Name-valued keys (``promptName``,
        ``contactFlowModuleName``, ``displayName``) get the target NAME.
        Sibling display labels follow the ref.
        """
        value = node.get(key)
        match = _PLACEHOLDER_FULL.match(value) if isinstance(value, str) else None
        if not match:
            return False
        placeholder, qualifier = match.group(1), match.group(2)
        parsed = self._parse_placeholder(placeholder)
        if parsed is None:
            ctx.unresolved.append(placeholder)
            return False
        token, _, decoded = parsed
        if key not in _REF_KEYS:
            node[key] = self._target_display_name(token, decoded, None) or decoded
            ctx.renamed += 1
            return True
        resolved = ctx.replacements.get(placeholder)
        if resolved is None:
            resolved = self._resolve_placeholder(token, decoded, {"where": "metadata"})
            ctx.replacements[placeholder] = resolved
        if token == "contact_flow_module":
            resolved = resolved.rsplit("/", 1)[-1].split(":", 1)[0]
        base = resolved[: -len(_LATEST)] if resolved.endswith(_LATEST) else resolved
        if qualifier:
            new_value = base + qualifier
        elif token in _LATEST_TOKENS and base:
            new_value = base + _LATEST
        else:
            new_value = resolved
        node[key] = new_value.replace(_LATEST + _LATEST, _LATEST)
        ctx.repaired += 1
        display = self._target_display_name(token, decoded, node.get("id") or node.get("arn"))
        if display:
            for display_key in _DISPLAY_KEYS:
                if isinstance(node.get(display_key), str) and node[display_key] != display:
                    node[display_key] = display
                    ctx.renamed += 1
        return True

    def _repair_dict_children(self, node: Any, ctx: _RepairContext) -> None:
        """Walk one metadata subtree, repairing placeholder refs and labels in place."""
        if isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, str) and _PLACEHOLDER_FULL.match(item):
                    holder = {"value": item}
                    self._repair_scalar(holder, "value", ctx)
                    node[index] = holder["value"]
                else:
                    self._repair_dict_children(item, ctx)
            return
        if not isinstance(node, dict):
            return
        for key in _REF_KEYS:
            self._repair_scalar(node, key, ctx)
        for key, child in list(node.items()):
            if key in _REF_KEYS:
                continue
            if isinstance(child, str):
                self._repair_scalar(node, key, ctx)
            elif isinstance(child, (dict, list)):
                self._repair_dict_children(child, ctx)

    # ------------------------------------------------------------------ rules
    def _apply_metadata_repair_rule(
        self, action: Dict[str, Any], entry: Dict[str, Any], rule: Tuple[str, str, str], ctx: _RepairContext
    ) -> bool:
        """Apply one ``(param path, metadata path, token)`` rule; returns True when the ACTION changed.

        * parameter still raw and the metadata names the resource -> re-point
          the parameter at the target resource of that name;
        * the metadata label then shows the target's name (env-swapped where
          the target differs).
        """
        param_path, meta_path, token = rule
        value = self._read_path(action, param_path)
        label = self._read_path(entry, meta_path)
        changed = False
        if isinstance(label, str) and label and not _PLACEHOLDER_FULL.match(label):
            if self._is_repair_candidate(value, token):
                target = self._resolve_resource_name(token, label, {"action_type": action.get("Type")})
                if target and target != value:
                    logger.info(
                        "Repaired %s.%s from metadata name %r: %s -> %s",
                        action.get("Identifier"),
                        param_path,
                        label,
                        value,
                        target,
                    )
                    self._write_path(action, param_path, target)
                    ctx.blocks_repaired += 1
                    changed = True
                    # Keep metadata refs to the old raw ID in step with the action.
                    old = re.search(_UUID, value or "")
                    new = re.search(_UUID, target)
                    if old and new:
                        pattern = re.compile(re.escape(old.group(0)), re.IGNORECASE)
                        for key, child in list(entry.items()):
                            if isinstance(child, dict):
                                for ref_key in _REF_KEYS:
                                    if isinstance(child.get(ref_key), str):
                                        child[ref_key] = pattern.sub(new.group(0), child[ref_key])
            display = self._target_display_name(token, label, self._read_path(action, param_path))
            if display and display != label and not _BARE_UUID_RE.match(display):
                self._write_path(entry, meta_path, display)
                ctx.renamed += 1
        return changed

    def _apply_repair_to_action(self, action: Dict[str, Any], entry: Dict[str, Any], ctx: _RepairContext) -> None:
        """All repairs for one action and its ActionMetadata entry.

        Order: metadata placeholders first (so labels are resolved), then the
        block's rules, then generic typed parameters (``QueueId``,
        ``PromptId``... labelled ``parameters.<P>.displayName``) with the batch
        index / metadata name as fallback, and finally the parameter labels
        computed from the Actions pass.
        """
        self._repair_dict_children(entry, ctx)
        for rule in _REPAIR_RULES.get(action.get("Type") or "", []):
            self._apply_metadata_repair_rule(action, entry, rule, ctx)
        params = action.get("Parameters") if isinstance(action.get("Parameters"), dict) else {}
        for param, token in _GENERIC_PARAM_TOKENS.items():
            value = params.get(param)
            if not self._is_repair_candidate(value, token):
                continue
            raw_id = value.rsplit("/", 1)[-1].split(":", 1)[0]
            label = self._read_path(entry, f"parameters.{param}.displayName")
            name = label if isinstance(label, str) and label else None
            name = (
                name
                or self._source_name_for_id(token, raw_id)
                or self._recover_raw_name(token, raw_id, action.get("Identifier"))
            )
            target = self._resolve_resource_name(token, name, {"action_type": action.get("Type"), "param": param})
            if target and target != value:
                params[param] = target
                ctx.blocks_repaired += 1
                logger.info(
                    "Repaired %s.%s raw %s -> %s (name=%s)", action.get("Identifier"), param, raw_id, target, name
                )
        labels = ctx.param_names.get(action.get("Identifier")) or {}
        params_meta = entry.get("parameters")
        if labels and isinstance(params_meta, dict):
            for param, display in labels.items():
                node = params_meta.get(param)
                if isinstance(node, dict) and display and node.get("displayName") != display:
                    node["displayName"] = display
                    ctx.renamed += 1

    def _repair_block_refs_from_metadata(
        self,
        content: Dict[str, Any],
        replacements: Optional[Dict[str, str]] = None,
        param_names: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> _RepairContext:
        """Repair one document's metadata AND its raw block refs; returns the context with counters.

        Every action is paired with its ActionMetadata entry (created empty
        when absent, so generic raw-parameter repair still runs); any other
        metadata subtree (snapshots, annotations) gets placeholder repair only.
        """
        ctx = _RepairContext(content=content, replacements=dict(replacements or {}), param_names=param_names or {})
        if not isinstance(content, dict):
            return ctx
        metadata = content.get("Metadata") if isinstance(content.get("Metadata"), dict) else None
        action_meta = (metadata or {}).get("ActionMetadata")
        action_meta = action_meta if isinstance(action_meta, dict) else {}
        seen = set()
        for action in content.get("Actions") or []:
            if not isinstance(action, dict):
                continue
            identifier = action.get("Identifier")
            entry = action_meta.get(identifier)
            self._apply_repair_to_action(action, entry if isinstance(entry, dict) else {}, ctx)
            seen.add(identifier)
        for identifier, entry in action_meta.items():
            if identifier not in seen and isinstance(entry, (dict, list)):
                self._repair_dict_children(entry, ctx)
        for key, value in list((metadata or {}).items()):
            if key != "ActionMetadata" and isinstance(value, (dict, list)):
                self._repair_dict_children(value, ctx)
        if ctx.repaired or ctx.renamed or ctx.blocks_repaired:
            logger.info(
                "Metadata repair: %s ref(s), %s display name(s), %s block ref(s) from metadata",
                ctx.repaired,
                ctx.renamed,
                ctx.blocks_repaired,
            )
        if ctx.unresolved:
            logger.warning("ActionMetadata refs left unresolved: %s", sorted(set(ctx.unresolved))[:20])
        return ctx
