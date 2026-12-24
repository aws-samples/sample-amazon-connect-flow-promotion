# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Data Table Resolver for Contact Flow Importer

``DataTableResolverMixin`` resolves Connect Data Table references.
Static references arrive tokenised by name (``${data_table_<name>}``) and are
resolved by ``_resolve_data_table``. Three further cases need care because the
exporter could not (or did not) tokenise them:

* **Raw source UUIDs** in lookup-block parameters (``DataTableId`` set to the
  source table's UUID - substitution disabled, or a legacy export). The
  table's *name* is recovered from the metadata tree
  (``_build_source_uuid_to_name``) and resolved in the target.
* **Dynamic paths** - a lookup block takes its ``DataTableId`` from a contact
  or flow attribute at runtime (``$.Attributes.tableId``,
  ``$.FlowAttributes['x']``). The JSONPath itself is left intact; the
  ``UpdateContactAttributes`` / ``UpdateFlowAttributes`` action that SETS
  that attribute is rewritten. This is ~40% of the mixin and is what a
  "static only" implementation silently breaks: the flow imports, then every
  lookup fails at runtime with ``ResourceNotFound``.
* **Data-Table-named attributes** consumed elsewhere (modules, other flows):
  attributes whose name says "data table" and whose value is a raw UUID.

When nothing resolves, an operator-pinned known-good table (override
``data_table`` / ``__fallback__``) is used so the flow imports and fails safe;
without one a typed dummy UUID is produced and reported.

Responsibilities:
  - _resolve_data_table                   : static name -> target DataTableId
  - _fallback_data_table_uuid             : known-good table when unresolvable
  - _build_source_uuid_to_name            : source DataTableId -> name from metadata
  - _replace_one_data_table_uuid          : map one raw source DataTableId
  - _resolve_data_table_ids               : raw DataTableIds in lookup parameters (entry point)
  - _resolve_uuid_from_flow_attr          : find the actions that SET an attribute
  - _normalize_one_dynamic_path           : rewrite the setters for one path
  - _normalize_dynamic_data_table_ids     : every dynamic $.Attributes[...] DataTableId
  - _map_flow_attribute_data_table_uuids  : Data-Table-named attributes
  - _data_table_display_name_for_uuid     : target name for console display
"""

import logging
import re
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_BARE_UUID = re.compile(r"^(" + _UUID + r")((?::[^\s\"]*)?)$")
#: Parameter / attribute names that hold a DataTableId (``DataTableId``,
#: ``dataTableId``, ``data_table_id``, ``DataTableArn``...).
_DATA_TABLE_KEY = re.compile(r"data_?table", re.IGNORECASE)
#: $.Attributes.name | $.Attributes['name'] | $.FlowAttributes["name"]
_DYNAMIC_PATH = re.compile(r"^\$\.(Attributes|FlowAttributes)(?:\.([A-Za-z0-9_\-]+)|\[['\"]([^'\"]+)['\"]\])")
_SETTER_ACTIONS = {"Attributes": "UpdateContactAttributes", "FlowAttributes": "UpdateFlowAttributes"}
_DISPLAY_KEYS = ("displayName", "text", "name", "label")
_FALLBACK_KEY = "__fallback__"


class DataTableResolverMixin:
    """Resolve Data Table references the generic placeholder pipeline cannot type."""

    # ------------------------------------------------------------------ static
    def _fallback_data_table_uuid(self) -> Optional[str]:
        """Operator-pinned known-good DataTableId, or None.

        Taken from the override store (token ``data_table``, key
        ``__fallback__``) as either a DataTableId or a table name. There is no
        implicit fallback: pointing an unresolved lookup at an arbitrary table
        would return wrong data instead of failing.
        """
        pinned = self.get_override("data_table", _FALLBACK_KEY)
        if not pinned:
            return None
        if _BARE_UUID.match(pinned):
            return pinned
        entry = self._load_connect_data_tables().get(pinned)
        if entry is None:
            logger.warning("Fallback Data Table %r (override) does not exist in the target", pinned)
            return None
        return entry["id"]

    def _resolve_data_table(self, name: str) -> Tuple[str, str]:
        """Static Data Table name -> ``(target DataTableId, source)``; never raises.

        Resolution order is the global one: live by name (exact, then
        case-insensitive, then env-swapped), override, fallback, dummy.
        """
        tables = self._load_connect_data_tables()
        for candidate in self._name_candidates(name):
            entry = tables.get(candidate) or {k.lower(): v for k, v in tables.items()}.get(candidate.lower())
            if entry and entry.get("id"):
                return entry["id"], "live"
        override = self.get_override("data_table", name)
        if override:
            if _BARE_UUID.match(override):
                return override, "override"
            entry = tables.get(override)
            if entry:
                return entry["id"], "override"
        fallback = self._fallback_data_table_uuid()
        if fallback:
            logger.warning("Data Table %r not in target; using fallback DataTableId %s", name, fallback)
            self._report["warnings"].append(f"data_table {name} -> fallback {fallback}")
            return fallback, "fallback"
        dummy = self._generate_dummy_arn("data_table", self.encode_token(name), self._get_account_id(), self.region)
        return dummy, "dummy"

    def _data_table_display_name_for_uuid(self, target_uuid: str) -> Optional[str]:
        """Target table name for a target DataTableId - what the console should display."""
        wanted = (target_uuid or "").split(":", 1)[0].lower()
        if not wanted:
            return None
        for name, entry in self._load_connect_data_tables().items():
            if (entry.get("id") or "").lower() == wanted:
                return name
        return None

    # ------------------------------------------------------------------ source map
    def _build_source_uuid_to_name(self, content: Any) -> Dict[str, str]:
        """Source DataTableId -> name, harvested from the metadata tree.

        The console records the selected table under the lookup action's
        metadata as ``parameters.DataTableId.displayName`` or as
        ``{"id": <uuid>, "text": <name>}`` under a data-table-ish key; that
        pairing is the only place a raw export still carries the table's
        portable name.
        """
        mapping: Dict[str, str] = {}
        if not isinstance(content, dict):
            return mapping
        actions = {a.get("Identifier"): a for a in content.get("Actions") or [] if isinstance(a, dict)}
        metadata = content.get("Metadata") if isinstance(content.get("Metadata"), dict) else {}
        action_meta = metadata.get("ActionMetadata") if isinstance(metadata.get("ActionMetadata"), dict) else {}

        # 1. parameters.<DataTableId>.displayName next to the action's raw value
        for action_id, entry in action_meta.items():
            params_meta = entry.get("parameters") if isinstance(entry, dict) else None
            params = (actions.get(action_id) or {}).get("Parameters")
            if not isinstance(params_meta, dict) or not isinstance(params, dict):
                continue
            for key, node in params_meta.items():
                value = params.get(key)
                if not (_DATA_TABLE_KEY.search(key) and isinstance(value, str) and isinstance(node, dict)):
                    continue
                match = _BARE_UUID.match(value)
                label = node.get("displayName") or node.get("text")
                if match and isinstance(label, str) and label:
                    mapping[match.group(1).lower()] = label

        # 2. {"id": <uuid>, "text": <name>} anywhere under a data-table-ish key
        def walk(node: Any, under_data_table: bool) -> None:
            if isinstance(node, list):
                for item in node:
                    walk(item, under_data_table)
                return
            if not isinstance(node, dict):
                return
            display = next((node[k] for k in _DISPLAY_KEYS if isinstance(node.get(k), str) and node[k]), None)
            for key, value in node.items():
                keyed = under_data_table or bool(_DATA_TABLE_KEY.search(key))
                if isinstance(value, str) and display and keyed:
                    match = _BARE_UUID.match(value)
                    if match and display.lower() != match.group(1).lower():
                        mapping.setdefault(match.group(1).lower(), display)
                elif isinstance(value, (dict, list)):
                    walk(value, keyed)

        walk(metadata, False)
        if mapping:
            logger.debug("Source DataTableId -> name from metadata: %s", mapping)
        return mapping

    def _replace_one_data_table_uuid(self, value: str, source_map: Dict[str, str]) -> Tuple[str, bool]:
        """Map one raw source DataTableId (``<uuid>[:qualifier]``) -> ``(new_value, changed)``.

        A UUID that already exists in the target (same-instance re-import) is
        left alone. Unmappable UUIDs are left unchanged and reported rather
        than replaced by a dummy: a raw UUID at least points at the right
        table when source and target share an instance.
        """
        match = _BARE_UUID.match(value) if isinstance(value, str) else None
        if not match:
            return value, False
        uuid, qualifier = match.group(1), match.group(2)
        target_ids = {(e.get("id") or "").lower() for e in self._load_connect_data_tables().values()}
        if uuid.lower() in target_ids:
            return value, False
        name = source_map.get(uuid.lower())
        if name:
            target, _source = self._resolve_data_table(name)
            return target + qualifier, target != uuid
        override = self.get_override("data_table", uuid)
        out_of_scope = self._override_out_of_scope("data_table", override) if override else None
        if out_of_scope:
            logger.warning("Override for DataTableId %s ignored: %s (%r)", uuid, out_of_scope, override)
            self._report["warnings"].append(f"data_table {uuid} override ignored: {out_of_scope}")
        elif override:
            return override + qualifier, True
        fallback = self._fallback_data_table_uuid()
        if fallback:
            logger.warning("DataTableId %s unresolvable; using fallback %s", uuid, fallback)
            self._report["warnings"].append(f"data_table {uuid} -> fallback {fallback}")
            return fallback + qualifier, True
        logger.warning("DataTableId %s unresolvable and no fallback configured; left unchanged", uuid)
        self._report["warnings"].append(f"data_table {uuid} unresolved")
        return value, False

    # ------------------------------------------------------------------ parameters (entry point)
    def _resolve_data_table_ids(self, content: Any) -> int:
        """Resolve every raw / dynamic Data Table reference in ``content``; returns refs changed.

        Order matters: raw ``DataTableId`` parameters first, then dynamic
        paths (whose setters may hold the same raw UUIDs), then free-standing
        Data-Table-named attributes, and finally the metadata display names of
        everything that was rewritten.
        """
        if not isinstance(content, dict) or not isinstance(content.get("Actions"), list):
            return 0
        source_map = self._build_source_uuid_to_name(content)
        replaced: Dict[str, str] = {}
        changed = 0

        def visit(node: Any) -> None:
            nonlocal changed
            if isinstance(node, dict):
                for key, value in list(node.items()):
                    if isinstance(value, str) and _DATA_TABLE_KEY.search(key) and not _DYNAMIC_PATH.match(value):
                        new_value, did_change = self._replace_one_data_table_uuid(value, source_map)
                        if did_change:
                            replaced[value.split(":", 1)[0].lower()] = new_value
                            node[key] = new_value
                            changed += 1
                    elif isinstance(value, (dict, list)):
                        visit(value)
            elif isinstance(node, list):
                for item in node:
                    visit(item)

        for action in content["Actions"]:
            if isinstance(action, dict):
                visit(action.get("Parameters"))
        changed += self._normalize_dynamic_data_table_ids(content, source_map)
        changed += self._map_flow_attribute_data_table_uuids(content, source_map)

        # Display names: the console label (displayName / text) must name the TARGET table.
        metadata = content.get("Metadata")

        def relabel(node: Any) -> None:
            if isinstance(node, list):
                for item in node:
                    relabel(item)
            elif isinstance(node, dict):
                for key, value in list(node.items()):
                    if isinstance(value, str) and value.lower() in replaced:
                        node[key] = replaced[value.lower()]
                        label = self._data_table_display_name_for_uuid(replaced[value.lower()])
                        for display_key in _DISPLAY_KEYS:
                            if label and isinstance(node.get(display_key), str):
                                node[display_key] = label
                    elif isinstance(value, (dict, list)):
                        relabel(value)

        if replaced and isinstance(metadata, dict):
            relabel(metadata)
        if changed:
            logger.info("Resolved %s raw/dynamic DataTableId reference(s)", changed)
        return changed

    # ------------------------------------------------------------------ dynamic paths
    def _resolve_uuid_from_flow_attr(
        self, content: Any, scope: str, attribute: str
    ) -> List[Tuple[Dict[str, Any], str]]:
        """Locations ``(attributes_dict, attribute)`` where ``attribute`` is SET.

        ``scope`` is ``Attributes`` (contact attributes, set by
        ``UpdateContactAttributes``) or ``FlowAttributes`` (set by
        ``UpdateFlowAttributes``). Attribute names are case-sensitive in
        Connect, so the match is exact.
        """
        setter = _SETTER_ACTIONS.get(scope)
        found: List[Tuple[Dict[str, Any], str]] = []
        for action in (content or {}).get("Actions") or []:
            if not isinstance(action, dict) or action.get("Type") != setter:
                continue
            params = action.get("Parameters") or {}
            if scope == "Attributes":
                attributes = params.get("Attributes")
            else:
                attributes = params.get("FlowAttributes") or params.get("Attributes")
            if isinstance(attributes, dict) and attribute in attributes:
                found.append((attributes, attribute))
        return found

    def _normalize_one_dynamic_path(self, content: Any, path: str, source_map: Dict[str, str]) -> int:
        """Rewrite every setter of the attribute that ``path`` reads; returns values changed.

        ``UpdateFlowAttributes`` stores ``{"Value": ..., "IsSensitive": ...}``
        per attribute while ``UpdateContactAttributes`` stores a plain string;
        both shapes are handled.
        """
        match = _DYNAMIC_PATH.match(path)
        if not match:
            return 0
        scope, attribute = match.group(1), match.group(2) or match.group(3)
        locations = self._resolve_uuid_from_flow_attr(content, scope, attribute)
        if not locations:
            logger.info("Dynamic DataTableId path %s is set outside this flow; nothing to rewrite", path)
            return 0
        changed = 0
        for attributes, key in locations:
            value = attributes[key]
            if isinstance(value, dict) and isinstance(value.get("Value"), str):
                new_value, did_change = self._replace_one_data_table_uuid(value["Value"], source_map)
                if did_change:
                    value["Value"] = new_value
                    changed += 1
            elif isinstance(value, str):
                new_value, did_change = self._replace_one_data_table_uuid(value, source_map)
                if did_change:
                    attributes[key] = new_value
                    changed += 1
        return changed

    def _normalize_dynamic_data_table_ids(self, content: Any, source_map: Dict[str, str]) -> int:
        """Handle every ``DataTableId`` that is a ``$.Attributes[...]`` / ``$.FlowAttributes[...]`` path."""
        paths: Set[str] = set()

        def collect(node: Any) -> Iterator[str]:
            if isinstance(node, dict):
                for key, value in node.items():
                    if isinstance(value, str) and _DATA_TABLE_KEY.search(key) and _DYNAMIC_PATH.match(value):
                        yield value
                    elif isinstance(value, (dict, list)):
                        yield from collect(value)
            elif isinstance(node, list):
                for item in node:
                    yield from collect(item)

        for action in (content or {}).get("Actions") or []:
            if isinstance(action, dict):
                paths.update(collect(action.get("Parameters")))
        changed = sum(self._normalize_one_dynamic_path(content, path, source_map) for path in sorted(paths))
        if paths:
            logger.info("Dynamic DataTableId paths %s -> %s setter value(s) rewritten", sorted(paths), changed)
        return changed

    def _map_flow_attribute_data_table_uuids(self, content: Any, source_map: Dict[str, str]) -> int:
        """Data-Table-named attributes set to raw UUIDs (consumed by modules / other flows).

        A module that does the lookup receives the DataTableId through an
        attribute such as ``dataTableId``; the setter lives in the calling
        flow, so it is rewritten here even though no lookup block is present.
        """
        changed = 0
        for action in (content or {}).get("Actions") or []:
            if not isinstance(action, dict) or action.get("Type") not in _SETTER_ACTIONS.values():
                continue
            params = action.get("Parameters") or {}
            for attributes in (params.get("Attributes"), params.get("FlowAttributes")):
                if not isinstance(attributes, dict):
                    continue
                for name, value in list(attributes.items()):
                    if not _DATA_TABLE_KEY.search(name):
                        continue
                    raw = value.get("Value") if isinstance(value, dict) else value
                    if not isinstance(raw, str):
                        continue
                    new_value, did_change = self._replace_one_data_table_uuid(raw, source_map)
                    if did_change:
                        if isinstance(value, dict):
                            value["Value"] = new_value
                        else:
                            attributes[name] = new_value
                        changed += 1
        return changed
