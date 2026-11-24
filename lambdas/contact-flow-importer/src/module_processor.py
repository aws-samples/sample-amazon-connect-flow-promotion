# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Module Processor for Contact Flow Importer

``ModuleProcessorMixin`` holds everything specific to flow modules. Module
content is the most constrained by Connect's validator, which is why this is
the largest mixin:

* **Module UUID swapping** - exports may still carry the *source*
  module UUID in ``InvokeFlowModule.Parameters.FlowModuleId``. The module's
  name is recovered (batch index, then ActionMetadata) and the target UUID is
  swapped in as ``<uuid>:$LATEST`` - the qualifier ``InvokeFlowModule``
  requires. Renamed modules are found through ``_resolve_module_alias``.
* **Settings / ExternalInvocationConfiguration** - these sit OUTSIDE
  ``Content`` and drive the console's Module-settings designer. They are
  resolved, validated and re-applied on every update.
* **Invalid blocks** - some blocks are rejected inside modules. With
  ``STRIP_MODULE_INVALID_BLOCKS=true`` the offending blocks are removed (and
  transitions rewired) so the rest of the module imports; otherwise they are
  reported. ``DUMP_INVALID_MODULE_CONTENT`` / ``DUMP_INVALID_MODULE_TO_LOGS``
  write the rejected JSON to S3 / CloudWatch for diagnosis.
"""

import copy
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from botocore.exceptions import ClientError

from utils.errors import FlowValidationError

logger = logging.getLogger(__name__)

_LATEST = ":$LATEST"
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_BARE_UUID = re.compile(r"^(" + _UUID + r")(?::[^\s\"]*)?$")
_MODULE_ARN = re.compile(r"flow-module/(" + _UUID + r")")
_DISPLAY_KEYS = ("displayName", "text", "name", "label")
_SETTINGS_LIST_KEYS = ("InputParameters", "OutputParameters", "Transitions")
_TRUTHY = ("true", "1", "yes", "on")
#: Block types Connect rejects inside a flow module. Used for a pre-flight
#: warning (and stripping when enabled); the authoritative list is the
#: ``problems`` array of the validator's error, handled separately.
_MODULE_UNSUPPORTED_TYPES = frozenset(
    {"TransferToFlow", "InvokeFlowModule", "UpdateContactEventHooks", "TransferContactToQueue"}
)
_MODULE_TERMINAL_TYPE = "EndFlowModuleExecution"
_MAX_LOG_CHUNK = 200_000
#: Block types that set a module's outputs (checked against Settings.OutputParameters).
_MODULE_OUTPUT_TYPES = frozenset({"UpdateFlowModuleOutputs", "SetModuleOutputs", "SetFlowModuleOutputs"})
#: Designer grid used when a block has no position.
_GRID_X, _GRID_Y, _GRID_COLUMNS = 220, 160, 6


class ModuleProcessorMixin:
    """Module UUID swapping, Settings handling and validator edge cases."""

    # ------------------------------------------------------------------ identity
    @staticmethod
    def _module_latest_ref(module_id: str) -> str:
        """``<uuid>:$LATEST`` exactly once; an ARN or any other qualifier is normalised.

        Numeric version qualifiers (``:3``) are instance-specific and cannot
        be carried across environments, so they are replaced too.
        """
        bare = module_id.rsplit("/", 1)[-1] if module_id.startswith("arn:") else module_id
        return bare.split(":", 1)[0] + _LATEST

    def _register_source_modules(self, documents: List[Dict[str, Any]]) -> None:
        """Record ``source module UUID -> name`` for every module in the batch.

        The exporter's S3 payload carries ``resource_id`` (the SOURCE UUID);
        this is the most reliable name recovery for raw module references and
        is consulted before the metadata tree.
        """
        for document in documents:
            source_id = document.get("source_resource_id")
            if document.get("resource_type") == "contact_flow_module" and source_id:
                self._source_module_index[source_id.lower()] = document["resource_name"]
        if self._source_module_index:
            logger.debug("Source module index: %s", self._source_module_index)

    # ------------------------------------------------------------------ name recovery
    def _find_module_name_for_uuid(
        self, content: Any, module_uuid: str, action_id: Optional[str] = None
    ) -> Optional[str]:
        """Source module UUID -> module name (batch index, override, then metadata)."""
        if not module_uuid:
            return None
        indexed = self._source_module_index.get(module_uuid.lower())
        if indexed:
            return indexed
        pinned = self.get_override("contact_flow_module", module_uuid)
        if pinned and not _BARE_UUID.match(pinned):
            return pinned
        return self._find_module_name_in_metadata(content, module_uuid, action_id)

    def _find_module_name_in_metadata(
        self, content: Any, module_uuid: str, action_id: Optional[str] = None
    ) -> Optional[str]:
        """Module display name for ``module_uuid`` from ActionMetadata (own action first).

        Console shapes seen in exports, in order of reliability (the
        ``displayName`` forms are what the module picker writes):
        ``contactFlowModuleName``, ``parameters.FlowModuleId.displayName``, and
        ``{"id": <uuid>, "text": <name>}`` anywhere under the action.
        """
        if not isinstance(content, dict):
            return None
        action_meta = (content.get("Metadata") or {}).get("ActionMetadata") or {}
        if not isinstance(action_meta, dict):
            return None
        needle = module_uuid.lower()
        own = action_meta.get(action_id) if action_id else None
        if isinstance(own, dict):
            if isinstance(own.get("contactFlowModuleName"), str) and own["contactFlowModuleName"]:
                return own["contactFlowModuleName"]
            param_meta = (own.get("parameters") or {}).get("FlowModuleId")
            if isinstance(param_meta, dict):
                for key in _DISPLAY_KEYS:
                    if isinstance(param_meta.get(key), str) and param_meta[key]:
                        return param_meta[key]

        def near(node: Any) -> Optional[str]:
            if isinstance(node, dict):
                if any(isinstance(v, str) and needle in v.lower() for v in node.values()):
                    for key in _DISPLAY_KEYS + ("contactFlowModuleName",):
                        value = node.get(key)
                        if isinstance(value, str) and value and needle not in value.lower():
                            return value
                for value in node.values():
                    found = near(value)
                    if found:
                        return found
            elif isinstance(node, list):
                for item in node:
                    found = near(item)
                    if found:
                        return found
            return None

        ordered = ([own] if isinstance(own, dict) else []) + [v for k, v in action_meta.items() if k != action_id]
        for entry in ordered:
            found = near(entry)
            if found:
                return found
        return None

    def _resolve_module_alias(self, name: str) -> List[str]:
        """Candidate target names for a module (handles renamed modules).

        Order: an override that maps the source name to a new NAME (operators
        record renames in the mapping store under ``contact_flow_module``),
        the name itself, then the env-swapped / separator-normalised variants.
        A module renamed between environments (``MOD-Auth`` ->
        ``MOD-Authentication``) would otherwise resolve to a dummy and every
        invoking flow would break.
        """
        candidates: List[str] = []
        pinned = self.get_override("contact_flow_module", name)
        if pinned and not _BARE_UUID.match(pinned):
            candidates.append(pinned)
        for candidate in self._name_candidates(name):
            if candidate not in candidates:
                candidates.append(candidate)
        # Separator drift between environments ("MOD-Auth" vs "MOD_Auth"),
        # applied to every candidate so it combines with the env swap.
        for base in list(candidates):
            for variant in (base.replace("_", "-"), base.replace("-", "_"), base.replace(" ", "_")):
                if variant not in candidates:
                    candidates.append(variant)
        return candidates

    def _target_module_id(self, name: str) -> Optional[str]:
        """Module name (through aliases) -> bare target module UUID, or None."""
        modules = self._load_connect_modules()
        folded = {k.lower(): v for k, v in modules.items()}
        for candidate in self._resolve_module_alias(name):
            entry = modules.get(candidate) or folded.get(candidate.lower())
            if entry and entry.get("id"):
                if candidate != name:
                    logger.info("Module %r resolved via alias/env swap to %r", name, candidate)
                return entry["id"]
        pinned = self.get_override("contact_flow_module", name)
        if pinned and _BARE_UUID.match(pinned):
            return pinned.split(":", 1)[0]
        return None

    # ------------------------------------------------------------------ uuid swapping
    def _swap_module_uuids(self, content: Any) -> int:
        """Swap raw source module UUIDs/ARNs in InvokeFlowModule for target ``<uuid>:$LATEST``.

        Placeholders are left for the resolver; UUIDs already valid in the
        target only get the qualifier normalised. Returns the number of
        source UUIDs swapped for a different target UUID.
        """
        if not isinstance(content, dict) or not isinstance(content.get("Actions"), list):
            return 0
        target_ids = {(v.get("id") or "").lower() for v in self._load_connect_modules().values()}
        swapped = 0
        for action in content["Actions"]:
            if not isinstance(action, dict) or action.get("Type") != "InvokeFlowModule":
                continue
            params = action.get("Parameters")
            value = params.get("FlowModuleId") if isinstance(params, dict) else None
            if not isinstance(value, str) or value.startswith("${"):
                continue
            arn_match = _MODULE_ARN.search(value)
            match = _BARE_UUID.match(value)
            source_uuid = arn_match.group(1) if arn_match else (match.group(1) if match else None)
            if not source_uuid:
                continue
            if source_uuid.lower() in target_ids:
                params["FlowModuleId"] = self._module_latest_ref(source_uuid)
                continue
            action_id = action.get("Identifier", "")
            name = self._find_module_name_for_uuid(content, source_uuid, action_id)
            target = self._target_module_id(name) if name else None
            if not target:
                logger.warning(
                    "Cannot swap source module UUID %s (name=%s); left for dummy handling", source_uuid, name
                )
                self._report["warnings"].append(f"module uuid {source_uuid} not swapped (name={name})")
                continue
            params["FlowModuleId"] = self._module_latest_ref(target)
            action_meta = (content.get("Metadata") or {}).get("ActionMetadata") or {}
            if action_id in action_meta:
                pattern = re.compile(re.escape(source_uuid), re.IGNORECASE)
                action_meta[action_id] = json.loads(pattern.sub(target, json.dumps(action_meta[action_id])))
            swapped += 1
        if swapped:
            logger.info("Swapped %s source module UUID(s)", swapped)
        return swapped

    # ------------------------------------------------------------------ settings
    @staticmethod
    def _validate_module_settings(settings: Any, module_name: str) -> List[str]:
        """Structural checks; returns warnings, raises on a fatal shape problem.

        Connect stores Settings verbatim, so a malformed document is accepted
        by the API and only breaks later in the designer - catch it here.
        """
        if not isinstance(settings, dict):
            raise FlowValidationError(f"{module_name}: module_settings must be a JSON object")
        warnings: List[str] = []
        for key in _SETTINGS_LIST_KEYS:
            if key not in settings:
                continue
            entries = settings[key]
            if not isinstance(entries, list):
                raise FlowValidationError(f"{module_name}: module_settings.{key} must be a list")
            names = [
                e.get("Name") or e.get("ReferenceName") or e.get("DisplayName") for e in entries if isinstance(e, dict)
            ]
            duplicates = sorted({n for n in names if n and names.count(n) > 1})
            if duplicates:
                warnings.append(f"{module_name}: duplicate {key} names {duplicates}")
        return warnings

    def _resolve_module_settings(self, settings: Any, module_name: str) -> Optional[str]:
        """Settings (dict or JSON string) -> resolved, validated JSON string (or None).

        Settings can hold placeholders (default values pointing at queues or
        prompts) and env tokens in descriptions; both are handled here.
        """
        if isinstance(settings, (dict, list)):
            settings = json.dumps(settings)
        if not isinstance(settings, str) or not settings.strip():
            return None
        resolved = self._resolve_text(settings, {"where": "module_settings", "module": module_name})
        try:
            parsed = json.loads(resolved)
        except ValueError as exc:
            raise FlowValidationError(f"{module_name}: module_settings is not valid JSON: {exc}") from exc
        for warning in self._validate_module_settings(parsed, module_name):
            logger.warning(warning)
            self._report["warnings"].append(warning)
        return json.dumps(parsed)

    @staticmethod
    def _prepare_external_invocation(external: Any, module_name: str) -> Optional[Dict[str, Any]]:
        """Validate ``ExternalInvocationConfiguration`` (``{"Enabled": bool}``)."""
        if external in (None, {}):
            return None
        if not isinstance(external, dict):
            raise FlowValidationError(f"{module_name}: external_invocation_configuration must be an object")
        if "Enabled" in external and not isinstance(external["Enabled"], bool):
            raise FlowValidationError(f"{module_name}: external_invocation_configuration.Enabled must be boolean")
        return external

    def _prepare_module_payload(self, document: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Return ``(settings_json_string, external_invocation_configuration)``.

        Malformed Settings raise ``FlowValidationError`` rather than silently
        stripping the module's schema.
        """
        name = document.get("resource_name") or "module"
        settings = self._resolve_module_settings(document.get("module_settings"), name)
        external = self._prepare_external_invocation(document.get("external_invocation_configuration"), name)
        return settings, external

    # ------------------------------------------------------------------ invalid blocks
    @staticmethod
    def _module_invalid_blocks(content: Any) -> List[str]:
        """Identifiers of blocks whose Type is not allowed inside a module."""
        if not isinstance(content, dict):
            return []
        return [
            a.get("Identifier")
            for a in content.get("Actions") or []
            if isinstance(a, dict) and a.get("Type") in _MODULE_UNSUPPORTED_TYPES and a.get("Identifier")
        ]

    def _rewire_module_transitions(self, content: Dict[str, Any], removed: Dict[str, Optional[str]]) -> int:
        """Point every transition into a removed block at that block's own successor.

        ``removed`` maps removed Identifier -> its ``NextAction`` (None when it
        had none, in which case the module's terminal block is used). Chains of
        removed blocks are followed so no transition is left dangling.
        """
        terminal: Optional[str] = None

        def target_for(identifier: str) -> str:
            nonlocal terminal
            seen: Set[str] = set()
            while identifier in removed and identifier not in seen:
                seen.add(identifier)
                nxt = removed[identifier]
                if nxt is None:
                    if terminal is None:
                        terminal = next(
                            (
                                a["Identifier"]
                                for a in content.get("Actions") or []
                                if isinstance(a, dict) and a.get("Type") == _MODULE_TERMINAL_TYPE
                            ),
                            None,
                        )
                    if terminal is None:
                        start = json.dumps(content.get("StartAction"))
                        terminal = str(uuid.uuid5(uuid.NAMESPACE_URL, "module-terminal/" + start))
                        content.setdefault("Actions", []).append(
                            {"Identifier": terminal, "Type": _MODULE_TERMINAL_TYPE, "Parameters": {}, "Transitions": {}}
                        )
                    return terminal
                identifier = nxt
            return identifier

        rewired = 0
        for action in content.get("Actions") or []:
            transitions = action.get("Transitions") if isinstance(action, dict) else None
            if not isinstance(transitions, dict):
                continue
            if transitions.get("NextAction") in removed:
                transitions["NextAction"] = target_for(transitions["NextAction"])
                rewired += 1
            for branch_key in ("Errors", "Conditions"):
                for branch in transitions.get(branch_key) or []:
                    if isinstance(branch, dict) and branch.get("NextAction") in removed:
                        branch["NextAction"] = target_for(branch["NextAction"])
                        rewired += 1
        if content.get("StartAction") in removed:
            content["StartAction"] = target_for(content["StartAction"])
            rewired += 1
        return rewired

    def _strip_module_blocks(self, content: Dict[str, Any], identifiers: List[str]) -> Tuple[Dict[str, Any], List[str]]:
        """Remove ``identifiers`` from a copy of ``content``; returns ``(new_content, removed)``.

        Metadata entries of removed blocks are dropped too - the designer
        otherwise shows ghost blocks with no action behind them.
        """
        stripped = copy.deepcopy(content)
        wanted = set(identifiers)
        removed: Dict[str, Optional[str]] = {}
        kept = []
        for action in stripped.get("Actions") or []:
            if isinstance(action, dict) and action.get("Identifier") in wanted:
                removed[action["Identifier"]] = (action.get("Transitions") or {}).get("NextAction")
            else:
                kept.append(action)
        if not removed:
            return content, []
        stripped["Actions"] = kept
        rewired = self._rewire_module_transitions(stripped, removed)
        action_meta = (stripped.get("Metadata") or {}).get("ActionMetadata")
        if isinstance(action_meta, dict):
            for identifier in removed:
                action_meta.pop(identifier, None)
        logger.warning(
            "Stripped %s module block(s) %s (%s transition(s) rewired)", len(removed), sorted(removed), rewired
        )
        self._report["warnings"].append(f"module blocks stripped: {sorted(removed)}")
        return stripped, sorted(removed)

    def _dump_invalid_module_content(self, name: str, content: Any, exc: BaseException) -> Optional[str]:
        """Write rejected module JSON for diagnosis (S3 and/or logs); returns the S3 key.

        Controlled by ``DUMP_INVALID_MODULE_CONTENT`` (S3, under
        ``{ARCHIVE_ROOT}/invalid-modules/``) and ``DUMP_INVALID_MODULE_TO_LOGS``
        (CloudWatch, chunked to stay under the event size limit). The
        validator's message alone rarely says *which* block is wrong.
        """
        to_s3 = os.environ.get("DUMP_INVALID_MODULE_CONTENT", "false").strip().lower() in _TRUTHY
        to_logs = os.environ.get("DUMP_INVALID_MODULE_TO_LOGS", "false").strip().lower() in _TRUTHY
        if not (to_s3 or to_logs):
            return None
        record = {
            "module": name,
            "target_env": self.target_env,
            "instance_id": self.connect.instance_id,
            "error": str(exc),
            "problems": exc.response.get("problems") if isinstance(exc, ClientError) else None,
            "content": content,
        }
        key = None
        if to_s3 and self.s3_client is not None and self.export_bucket:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)
            key = self.s3_client.put_json(
                self.export_bucket, f"{self.archive_root}/invalid-modules/{self.target_env}/{safe}_{stamp}.json", record
            )
            if key:
                logger.error("Rejected module %s content written to s3://%s/%s", name, self.export_bucket, key)
        if to_logs:
            text = json.dumps(record, default=str)
            for index in range(0, len(text), _MAX_LOG_CHUNK):
                logger.error(
                    "Rejected module %s content [part %s]: %s",
                    name,
                    index // _MAX_LOG_CHUNK + 1,
                    text[index : index + _MAX_LOG_CHUNK],
                )
        return key

    def _preflight_module_content(self, name: str, content: Dict[str, Any], settings: Any = None) -> Dict[str, Any]:
        """Fix or report module validator traps before the first API call.

        * blocks Connect rejects inside modules (static list);
        * output blocks setting undeclared outputs (``_collect_removable_setoutputs``);
        * transitions pointing at blocks that do not exist (``_collect_missing_transitions``).

        With ``STRIP_MODULE_INVALID_BLOCKS=true`` the first two are removed
        (transitions rewired) and dangling transitions are pointed at the
        module's terminal block; otherwise all three are reported. Missing
        designer positions are always filled (``_ensure_action_positions``).
        """
        strip = os.environ.get("STRIP_MODULE_INVALID_BLOCKS", "false").strip().lower() in _TRUTHY
        invalid = self._module_invalid_blocks(content) + self._collect_removable_setoutputs(content, settings)
        if invalid and strip:
            content, _ = self._strip_module_blocks(content, invalid)
        elif invalid:
            logger.warning("Module %s contains block(s) Connect rejects in modules: %s", name, invalid)
            self._report["warnings"].append(f"module {name}: unsupported blocks {invalid}")
        dangling = self._collect_missing_transitions(content)
        if dangling and strip:
            content = copy.deepcopy(content)
            self._rewire_module_transitions(content, {target: None for _, target in dangling})
            logger.warning("Module %s: %s dangling transition(s) pointed at the terminal block", name, len(dangling))
        elif dangling:
            logger.warning("Module %s has transition(s) to missing blocks: %s", name, dangling[:10])
            self._report["warnings"].append(f"module {name}: dangling transitions {dangling[:10]}")
        if not self._is_module_content(content) and content.get("Actions"):
            logger.warning("Module %s content has no EndFlowModuleExecution block - is it a flow export?", name)
        self._ensure_action_positions(content)
        return content

    def _handle_module_validation_error(
        self, name: str, content: Dict[str, Any], exc: BaseException
    ) -> Optional[Dict[str, Any]]:
        """React to a rejected module; return stripped content to retry with, or None.

        The rejected payload is dumped first (when enabled) so the evidence
        survives even if the retry succeeds. Only validator errors are
        handled; throttling and permissions are not content problems.
        """
        code = (exc.response.get("Error") or {}).get("Code", "") if isinstance(exc, ClientError) else ""
        if code not in (
            "InvalidContactFlowModuleException",
            "InvalidContactFlowException",
            "InvalidParameterException",
        ):
            return None
        self._dump_invalid_module_content(name, content, exc)
        if os.environ.get("STRIP_MODULE_INVALID_BLOCKS", "false").strip().lower() not in _TRUTHY:
            return None
        # The validator's ``problems`` messages quote the offending block's Identifier.
        problems = exc.response.get("problems") or exc.response.get("Problems") or []
        text = " ".join(str(p.get("message") if isinstance(p, dict) else p) for p in problems)
        text += " " + str((exc.response.get("Error") or {}).get("Message", ""))
        named = [a.get("Identifier") for a in content.get("Actions") or [] if isinstance(a, dict)]
        offending = [i for i in named if i and i in text] or self._module_invalid_blocks(content)
        if not offending:
            logger.warning("Module %s rejected but no offending block could be identified: %s", name, exc)
            return None
        stripped, removed = self._strip_module_blocks(content, offending)
        return stripped if removed else None

    # ------------------------------------------------------------------ module shape
    @staticmethod
    def _is_module_structure(document: Dict[str, Any]) -> bool:
        """True when an export document describes a flow module (by resource type or ``type``)."""
        return (document or {}).get("resource_type") == "contact_flow_module" or (document or {}).get(
            "type"
        ) == "CONTACT_FLOW_MODULE"

    @staticmethod
    def _is_module_content(content: Any) -> bool:
        """True when ``content`` looks like MODULE content rather than flow content.

        A module ends with ``EndFlowModuleExecution`` (flows cannot use it) or
        is marked ``contactFlowModule`` in its designer metadata. Used to catch
        a flow export that was mistakenly placed in the modules folder - the
        validator would reject it with an opaque message.
        """
        if not isinstance(content, dict):
            return False
        metadata = content.get("Metadata") if isinstance(content.get("Metadata"), dict) else {}
        if str(metadata.get("type") or "").lower() in ("contactflowmodule", "flowmodule"):
            return True
        return any(isinstance(a, dict) and a.get("Type") == _MODULE_TERMINAL_TYPE for a in content.get("Actions") or [])

    @staticmethod
    def _collect_placed_coords(action_meta: Dict[str, Any]) -> Set[Tuple[int, int]]:
        """Grid cells already occupied by a positioned block (so new positions never overlap)."""
        placed: Set[Tuple[int, int]] = set()
        for entry in (action_meta or {}).values():
            position = entry.get("position") if isinstance(entry, dict) else None
            if isinstance(position, dict) and isinstance(position.get("x"), (int, float)):
                placed.add((int(position["x"]) // _GRID_X, int(position.get("y") or 0) // _GRID_Y))
        return placed

    @staticmethod
    def _assign_position(entry: Dict[str, Any], placed: Set[Tuple[int, int]], index: int) -> Dict[str, int]:
        """Give one metadata entry the next free grid position; returns the position.

        Blocks are laid out left-to-right, six per row, in action order -
        readable enough for an operator to tidy up, and never stacked.
        """
        slot = index
        while True:
            cell = (1 + slot % _GRID_COLUMNS, slot // _GRID_COLUMNS)
            if cell not in placed:
                break
            slot += 1
        placed.add(cell)
        position = {"x": cell[0] * _GRID_X + 40, "y": cell[1] * _GRID_Y + 40}
        entry["position"] = position
        return position

    def _ensure_action_positions(self, content: Dict[str, Any]) -> int:
        """Give every action without a designer position one; returns how many were added.

        Content that was stripped / rewired, hand-built or produced by an
        older exporter can lack ``ActionMetadata[id].position``; the module
        designer then stacks those blocks at (0, 0) where they cannot be
        selected. Positions are cosmetic, so existing ones are never moved.
        """
        if not isinstance(content, dict):
            return 0
        metadata = content.setdefault("Metadata", {})
        if not isinstance(metadata, dict):
            return 0
        action_meta = metadata.setdefault("ActionMetadata", {})
        if not isinstance(action_meta, dict):
            return 0
        placed = self._collect_placed_coords(action_meta)
        added = 0
        for index, action in enumerate(content.get("Actions") or []):
            identifier = action.get("Identifier") if isinstance(action, dict) else None
            if not identifier:
                continue
            entry = action_meta.setdefault(identifier, {})
            if not isinstance(entry, dict) or isinstance(entry.get("position"), dict):
                continue
            self._assign_position(entry, placed, index)
            added += 1
        metadata.setdefault("entryPointPosition", {"x": 40, "y": 40})
        if added:
            logger.info("Assigned designer positions to %s block(s)", added)
        return added

    @staticmethod
    def _collect_missing_transitions(content: Any) -> List[Tuple[str, str]]:
        """``(action_id, target)`` for every transition pointing at a block that does not exist.

        A dangling ``NextAction`` is the usual result of a hand edit or an
        earlier strip; Connect rejects the whole module for it without saying
        which transition is wrong.
        """
        if not isinstance(content, dict):
            return []
        identifiers = {a.get("Identifier") for a in content.get("Actions") or [] if isinstance(a, dict)}
        missing: List[Tuple[str, str]] = []
        for action in content.get("Actions") or []:
            transitions = action.get("Transitions") if isinstance(action, dict) else None
            if not isinstance(transitions, dict):
                continue
            targets = [transitions.get("NextAction")]
            for branch_key in ("Errors", "Conditions"):
                targets += [b.get("NextAction") for b in transitions.get(branch_key) or [] if isinstance(b, dict)]
            for target in targets:
                if target and target not in identifiers:
                    missing.append((action.get("Identifier"), target))
        start = content.get("StartAction")
        if start and identifiers and start not in identifiers:
            missing.append(("StartAction", start))
        return missing

    @staticmethod
    def _collect_removable_setoutputs(content: Any, settings: Any = None) -> List[str]:
        """Identifiers of module-output blocks that set outputs the module does not declare.

        A module may only set the outputs listed in ``Settings.OutputParameters``;
        an output block left over from an older interface version is rejected
        by the validator. Blocks with no undeclared outputs are kept.
        """
        if not isinstance(content, dict):
            return []
        if isinstance(settings, str):
            try:
                settings = json.loads(settings) if settings.strip() else {}
            except ValueError:
                settings = {}
        declared = {
            str(e.get("Name") or e.get("ReferenceName") or e.get("DisplayName"))
            for e in (settings or {}).get("OutputParameters") or []
            if isinstance(e, dict)
        }
        removable: List[str] = []
        for action in content.get("Actions") or []:
            if not isinstance(action, dict) or action.get("Type") not in _MODULE_OUTPUT_TYPES:
                continue
            params = action.get("Parameters") or {}
            outputs = params.get("Outputs") or params.get("ModuleOutputs") or params.get("OutputParameters") or {}
            names = (
                set(outputs)
                if isinstance(outputs, dict)
                else {str(o.get("Name")) for o in outputs if isinstance(o, dict)}
            )
            if names and not names <= declared:
                removable.append(action.get("Identifier"))
        return [r for r in removable if r]

    # ------------------------------------------------------------------ dependency helpers
    @staticmethod
    def _module_interface(settings: Any) -> Dict[str, List[str]]:
        """``{section: [names]}`` for InputParameters / OutputParameters / Transitions.

        Logged on update so a removed input (which breaks every invoking flow
        not in this batch) is visible in CloudWatch before it lands.
        """
        if isinstance(settings, str):
            try:
                settings = json.loads(settings) if settings.strip() else {}
            except ValueError:
                return {}
        if not isinstance(settings, dict):
            return {}
        return {
            section: sorted(
                str(e.get("Name") or e.get("ReferenceName") or e.get("DisplayName"))
                for e in settings.get(section) or []
                if isinstance(e, dict) and (e.get("Name") or e.get("ReferenceName") or e.get("DisplayName"))
            )
            for section in _SETTINGS_LIST_KEYS
        }

    def _invoked_module_names(self, content: Any) -> Set[str]:
        """Names of modules a flow invokes (placeholder key, batch index or metadata).

        Uses the same recovery chain as swapping so the dependency graph and
        the import agree on what a flow needs.
        """
        names: Set[str] = set()
        if not isinstance(content, dict):
            return names
        for action in content.get("Actions") or []:
            if not isinstance(action, dict) or action.get("Type") != "InvokeFlowModule":
                continue
            reference = (action.get("Parameters") or {}).get("FlowModuleId")
            if not isinstance(reference, str):
                continue
            if reference.startswith("${"):
                parsed = self._parse_placeholder(reference.split("}", 1)[0] + "}")
                if parsed and parsed[0] == "contact_flow_module":
                    names.add(parsed[2])
                continue
            match = _MODULE_ARN.search(reference) or _BARE_UUID.match(reference)
            if match:
                name = self._find_module_name_for_uuid(content, match.group(1), action.get("Identifier"))
                if name:
                    names.add(name)
        return names
