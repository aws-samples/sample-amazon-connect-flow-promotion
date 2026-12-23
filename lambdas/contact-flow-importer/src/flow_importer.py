# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Flow Importer for Contact Flow Importer

Creates and updates contact flows, flow modules and views in the target
instance. All functions are top-level; the Connect / S3 clients and the
``MappingResolver`` are module globals wired by
``lambda_handler._initialize_clients()`` (cold-start cost is paid once per
container, and tests swap them via ``_set_clients``).

Two-phase import - circular references are normal:

* **Phase 1 - stubs.** For every document whose resource does not yet exist,
  create a stub with the correct name and type (``_stub_contact_flow`` /
  ``_stub_module`` / ``_stub_view``). After this every ARN is resolvable.
* **Phase 2 - content.** Resolve each document's placeholders and overwrite
  the resource with its real content (``_upsert_connect_flow`` /
  ``_upsert_module`` / ``_upsert_view``).

Unresolved references: the resolver always yields a typed dummy + WARNING.
``event_handlers._find_unresolved`` inspects the replacement map; unless
``FORCE_IMPORT_WITH_DUMMIES=true`` a document with dummies is DEFERRED to the
next pass of the batch (its dependency may be imported by then) and only
fails on the final pass. ``STRIP_DATA_TABLE_BLOCKS=true`` removes Data Table
blocks whose ``DataTableId`` the target cannot satisfy instead of deferring.

Flow lookups ALWAYS pass the document's specific ContactFlowType (both in
``_stub_contact_flow`` and ``_upsert_connect_flow``): an ``AGENT_HOLD`` flow
must never match a same-named ``CONTACT_FLOW``.

Overwriting a resource that existed before the run (``_overwrite``):

* **Unchanged detection** - the payload is compared (canonical JSON) with the
  target's current state; an equal, published resource gets no update, no
  version and no journal entry (status ``unchanged``).
* **Version before update** (``CREATE_VERSION_BEFORE_UPDATE``, default true) -
  a best-effort immutable version of the current content, so an operator can
  always go back to what ran before; failures are logged and the update goes on.
* **Journal** (``begin_run(journal=True)``) - the previous state is recorded
  before the overwrite and ``rollback_changes`` restores it newest-first. An
  updated flow can go live transferring into a stub that then fails; the
  rollback puts the live flows back so no call is routed into a stub.
  Resources created in this run (stubs included) are never journaled: their
  previous state is "did not exist", and once the restored resources stop
  referencing them they carry no traffic.

``plan_documents`` answers "what would this change" without writing
anything, and ``publish_release`` moves a release alias on flows and modules
after a successful run.
"""

import copy
import hashlib
import json
import logging
import os
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from botocore.exceptions import ClientError

from connect_template import UnsupportedSchemaVersion, canonical_json, decode_key, schema_version_of
from utils.errors import FlowValidationError
from utils.errors import ImportError as FlowImportError

logger = logging.getLogger(__name__)

#: ContactFlowType -> ``Content.Metadata.type`` UI hint (selects the designer).
#: All 10 types are mapped so the ``'contactFlow'`` fallback is never reached;
#: a wrong hint makes the console treat the flow as ``agentTransfer``, which
#: blocks queue and phone-number associations.
_RESOURCE_TYPE_TO_UI_HINT: Dict[str, str] = {
    "CONTACT_FLOW": "contactFlow",
    "CUSTOMER_QUEUE": "customerQueue",
    "CUSTOMER_HOLD": "customerHold",
    "CUSTOMER_WHISPER": "customerWhisper",
    "AGENT_HOLD": "agentHold",
    "AGENT_WHISPER": "agentWhisper",
    "OUTBOUND_WHISPER": "outboundWhisper",
    "AGENT_TRANSFER": "agentTransfer",
    "QUEUE_TRANSFER": "queueTransfer",
    "CAMPAIGN": "campaign",
}
_GENERIC_TYPES = {"contact_flow_module": "CONTACT_FLOW_MODULE", "view": "VIEW"}
_SUPPORTED_RESOURCE_TYPES = ("contact_flow", "contact_flow_module", "view")
#: Keys accepted by CreateView/UpdateViewContent ``Content``; everything else
#: (Version, InputSchema, ...) is read-only output of DescribeView.
_VIEW_WRITABLE_KEYS = ("Template", "Actions")
_PLACEHOLDER_RE = re.compile(r"\$\{[A-Za-z0-9_]+\}")
_DATA_TABLE_KEY = re.compile(r"data_?table", re.IGNORECASE)
_TRUTHY = ("true", "1", "yes", "on")
#: Resource types that have versions and aliases a release can move (views have versions only).
_RELEASE_TYPES = ("contact_flow", "contact_flow_module")
_RELEASE_STATUSES = ("created", "updated", "unchanged")
#: Valid for both flow and module alias names (the module rule is the stricter one).
_ALIAS_NAME_RE = re.compile(r"^(?:[$0-9a-zA-Z][_-]?)+$")
#: Characters CreateViewVersion accepts in a version description (applied to all three types).
_VERSION_DESCRIPTION_UNSAFE = re.compile(r"[^A-Za-z0-9_.:/=+\-@,()' ]")
#: ARN path segment of each resource type (synthetic ARNs for plan-time set members).
_ARN_SEGMENTS = {"contact_flow": "contact-flow", "contact_flow_module": "flow-module", "view": "view"}
_PLAN_NAMESPACE = uuid.UUID("9b0f3f1e-3c4d-4b8a-9e2f-7a1c5d6e8f90")
#: Resolver attributes a plan keeps by reference (clients, not state).
_RESOLVER_CLIENT_ATTRIBUTES = ("connect", "s3_client")
_VALIDATION_CODES = (
    "InvalidContactFlowException",
    "InvalidContactFlowModuleException",
    "InvalidParameterException",
    "InvalidRequestException",
)

# Module-level client singletons - wired by lambda_handler._initialize_clients().
_CONNECT_CLIENT: Optional[Any] = None
_S3_CLIENT: Optional[Any] = None
_RESOLVER: Optional[Any] = None


# ==========================================================================
# Wiring and small helpers
# ==========================================================================
def _set_clients(connect_client: Any, s3_client: Any, resolver: Any) -> None:
    """Install the client singletons used by every function in this module.

    Also starts a fresh run: the clients are wired once per invocation, so
    nothing recorded for an earlier invocation (journal, resources created)
    can leak into this one even if ``begin_run`` is never called.
    """
    global _CONNECT_CLIENT, _S3_CLIENT, _RESOLVER
    _CONNECT_CLIENT, _S3_CLIENT, _RESOLVER = connect_client, s3_client, resolver
    _reset_run()


# ==========================================================================
# Run journal, plan and rollback - the interface event_handlers drives
# ==========================================================================
#: Previous state of every resource this run overwrote (rollback source), oldest first.
_JOURNAL: List[Dict[str, Any]] = []
#: ``created``: IDs of resources this run created; ``journaled``: IDs already in the journal.
_RUN: Dict[str, Any] = {"change_id": None, "journal": False, "created": set(), "journaled": set()}


def _reset_run(change_id: Optional[str] = None, journal: bool = False) -> None:
    """Clear the run state (journal, resources created) - shared by ``_set_clients`` and ``begin_run``."""
    _RUN.update({"change_id": change_id, "journal": bool(journal), "created": set(), "journaled": set()})
    _JOURNAL.clear()


def begin_run(change_id: Optional[str] = None, journal: bool = False) -> None:
    """Start an import run. ``journal=True`` records each overwrite so ``rollback_changes`` can undo it."""
    _reset_run(change_id, journal)


def journal_size() -> int:
    """Number of overwrites recorded in this run (sizes the rollback time reserve)."""
    return len(_JOURNAL)


def rollback_changes() -> List[Dict[str, Any]]:
    """Restore every resource this run overwrote, newest first. Never raises.

    Each journal entry is written back with the ordinary update call. A
    failed restore is reported and the remaining entries are still restored;
    restored entries leave the journal, failed ones stay (a second call
    retries only those).

    Returns ``[{"resource_type", "resource_name", "id", "status": "restored" | "restore_failed", "error"?,
    "previous_version"?, "note"?}]``.
    """
    rows: List[Dict[str, Any]] = []
    still_pending: List[Dict[str, Any]] = []
    for entry in reversed(_JOURNAL):
        row: Dict[str, Any] = {
            "resource_type": entry["resource_type"],
            "resource_name": entry["resource_name"],
            "id": entry["id"],
            "status": "restored",
        }
        if entry.get("previous_version") is not None:
            row["previous_version"] = entry["previous_version"]
        if entry.get("previous_status") == "SAVED":
            # The import published this draft-only resource and Connect cannot unpublish:
            # the restore puts the old draft content back as the published content.
            row["note"] = "was unpublished (SAVED) before the run; its previous content is restored as published"
        try:
            _restore_entry(entry)
            logger.warning(
                "Rolled back %s %s (%s) to its state before change %s",
                entry["resource_type"],
                entry["resource_name"],
                entry["id"],
                _RUN.get("change_id"),
            )
        except Exception as exc:  # noqa: BLE001 - one failed restore must not stop the others
            row.update(status="restore_failed", error=_error_text(exc))
            still_pending.append(entry)
            logger.error(
                "ROLLBACK FAILED for %s %s (%s): %s - restore it by hand%s",
                entry["resource_type"],
                entry["resource_name"],
                entry["id"],
                row["error"],
                f" (version {entry['previous_version']} holds its previous content)"
                if entry.get("previous_version") is not None
                else "",
            )
        rows.append(row)
    _JOURNAL[:] = list(reversed(still_pending))
    _RUN["journaled"] = {entry["id"] for entry in _JOURNAL}
    return rows


def plan_documents(documents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Read-only plan for an ordered set of normalised documents - nothing is written anywhere.

    Returns one row per document: ``{"resource_type", "resource_name", "type", "status": "planned" | "failed",
    "action": "create" | "update" | "unchanged", "unresolved": [{"token", "key", "reason"}], "warnings": [...],
    "changes": {"actions_added", "actions_removed", "actions_changed"} | None, "id"?, "arn"?, "error"?}``.
    Members of the set that do not exist in the target yet count as resolvable (the apply run creates
    them). A row is ``failed`` when it has unresolved references or could not be planned (``error``).

    Only List* / Describe* calls are made: no stub, no Create* / Update*, no mapping-store write. The
    resolver's state after the call equals its state before (the synthetic ARNs registered for set
    members are gone), because preflight runs this right before the real import.
    """
    if _CONNECT_CLIENT is None or _RESOLVER is None:
        raise RuntimeError("flow_importer clients not initialised (lambda_handler._initialize_clients)")
    snapshot = _snapshot_resolver()
    try:
        existing: Dict[str, Optional[Dict[str, Any]]] = {}
        errors: Dict[str, str] = {}
        for document in documents:
            key = _document_key(document)
            try:
                existing[key] = _find_existing(document)
            except Exception as exc:  # noqa: BLE001 - reported on the document's row
                existing[key], errors[key] = None, _error_text(exc)
        for document in documents:
            if existing[_document_key(document)] is None and _document_key(document) not in errors:
                _register_planned_member(document)
        rows = []
        for document in documents:
            key = _document_key(document)
            if key in errors:
                rows.append(_plan_row(document, None, error=errors[key]))
            else:
                rows.append(_plan_document(document, existing[key]))
        return rows
    finally:
        _restore_resolver(snapshot)


def publish_release(alias_name: str, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Point alias ``alias_name`` of every flow / module in ``results`` at a new version. Never raises.

    Called only after an apply run finished without failures. For each flow / module row with status
    created / updated / unchanged: create a version, then create the alias or move it to that version.
    On the first failure every alias this call already moved is moved back to its previous version (an
    alias this call created is kept, unreferenced) and the rows not yet attempted are reported as failed:
    after a failed release every pre-existing alias points where it did before. Versions stay (they are
    immutable).

    Returns ``[{"resource_type", "resource_name", "id", "version", "alias_id", "previous_version"?,
    "status": "released" | "release_failed" | "release_reverted", "error"?}]``.
    """
    eligible = [
        r
        for r in results or []
        if r.get("resource_type") in _RELEASE_TYPES and r.get("status") in _RELEASE_STATUSES and r.get("id")
    ]
    if not alias_name or not eligible:
        return []
    rows = [
        {
            "resource_type": r["resource_type"],
            "resource_name": r.get("resource_name"),
            "id": r["id"],
            "version": None,
            "alias_id": None,
            "status": "release_failed",
        }
        for r in eligible
    ]
    if not _ALIAS_NAME_RE.match(alias_name) or _CONNECT_CLIENT is None:
        reason = "importer clients not initialised" if _CONNECT_CLIENT is None else f"invalid alias name {alias_name!r}"
        for row in rows:
            row["error"] = reason
        logger.error("Release %s not published: %s", alias_name, reason)
        return rows
    moved: List[Dict[str, Any]] = []
    failure: Optional[str] = None
    for row in rows:
        if failure is not None:
            row["error"] = f"not attempted: release stopped after {failure} failed"
            continue
        try:
            _move_alias(row, alias_name)
            moved.append(row)
        except Exception as exc:  # noqa: BLE001 - reported per row, then every moved alias is reverted
            row["error"] = _error_text(exc)
            failure = f"{row['resource_type']} {row['resource_name']}"
            logger.error("Release %s failed for %s: %s", alias_name, failure, row["error"])
    if failure is not None:
        for row in reversed(moved):
            _revert_alias(row, alias_name)
    return rows


def _env_flag(raw: Optional[str], default: bool) -> bool:
    """Boolean environment flag read at call time (tests and config changes apply immediately)."""
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def _result(document: Dict[str, Any], status: str, **extra: Any) -> Dict[str, Any]:
    """Per-resource result row (the batch response and the SNS summary are built from these)."""
    result = {
        "resource_name": document.get("resource_name"),
        "resource_type": document.get("resource_type"),
        "type": document.get("type"),
        "status": status,
        "source": document.get("source"),
    }
    result.update(extra)
    return result


def _error_text(exc: BaseException) -> str:
    """Readable error incl. the ``problems`` list Connect returns for invalid content.

    ``InvalidContactFlowException`` puts the useful detail in
    ``response["problems"]`` - the message alone is just "the flow is invalid".
    """
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) or {}
        text = f"{error.get('Code')}: {error.get('Message')}"
        problems = exc.response.get("problems") or exc.response.get("Problems") or []
        if problems:
            text += " | problems: " + "; ".join(
                str(p.get("message") if isinstance(p, dict) else p) for p in problems[:10]
            )
        return text
    return f"{type(exc).__name__}: {exc}"


def _is_validation_error(exc: BaseException) -> bool:
    """True when Connect rejected the CONTENT (never fixed by retrying the same payload)."""
    return isinstance(exc, ClientError) and (exc.response.get("Error") or {}).get("Code") in _VALIDATION_CODES


# ==========================================================================
# Documents
# ==========================================================================
def _normalise_document(raw: Any, source: Optional[str] = None) -> Dict[str, Any]:
    """Accept the exporter's wrapped Git shape or its S3 payload shape.

    Raises ``FlowValidationError`` for anything that violates the contract -
    notably a contact flow without a valid *specific* ContactFlowType
    (importing an AGENT_HOLD flow as CONTACT_FLOW fails validation).
    """
    if not isinstance(raw, dict):
        raise FlowValidationError(f"{source or 'document'}: not a JSON object")
    try:
        schema_version = schema_version_of(raw)
    except UnsupportedSchemaVersion as exc:
        raise FlowValidationError(f"{source or 'document'}: {exc}") from exc
    resource_type = raw.get("resource_type") or "contact_flow"
    if resource_type not in _SUPPORTED_RESOURCE_TYPES:
        raise FlowValidationError(f"{source or 'document'}: unsupported resource_type {resource_type}")
    name = raw.get("resource_name") or raw.get("name")
    if not name:
        raise FlowValidationError(f"{source or 'document'}: missing resource_name")
    content = raw.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError as exc:
            raise FlowValidationError(f"{name}: content is not valid JSON ({exc})") from exc
    if not isinstance(content, dict):
        raise FlowValidationError(f"{name}: content must be an object")
    if resource_type == "contact_flow":
        flow_type = raw.get("type") or raw.get("contact_flow_type") or "CONTACT_FLOW"
        if flow_type == "CONTACT_FLOW" and raw.get("contact_flow_type") in _RESOURCE_TYPE_TO_UI_HINT:
            flow_type = raw["contact_flow_type"]
        if flow_type not in _RESOURCE_TYPE_TO_UI_HINT:
            raise FlowValidationError(f"{name}: unknown ContactFlowType {flow_type}")
    else:
        flow_type = _GENERIC_TYPES[resource_type]
    return {
        "resource_name": name,
        "resource_type": resource_type,
        "type": flow_type,
        "description": raw.get("description") or "",
        "content": content,
        "module_settings": raw.get("module_settings") if resource_type == "contact_flow_module" else None,
        "external_invocation_configuration": (
            raw.get("external_invocation_configuration") if resource_type == "contact_flow_module" else None
        ),
        # S3 payloads carry the SOURCE id/instance - used for raw UUID repair.
        "source_resource_id": raw.get("resource_id"),
        "source_instance_id": raw.get("instance_id"),
        "source": source,
        # Source status (PUBLISHED | SAVED); None for schema-1 templates, treated as published.
        "status": (str(raw["status"]).upper() if raw.get("status") else None),
        "schema_version": schema_version,
    }


def _seed_content_metadata_ui_hints(
    content: Dict[str, Any],
    flow_name: str,
    resource_type_upper: str,
    description: str,
    status: str = "PUBLISHED",
) -> Dict[str, Any]:
    """Seed ``Content.Metadata.{type,name,description,status,hash}`` with ``setdefault``.

    ``DescribeContactFlow`` does not return the flow-designer UI hints, so a
    newly created flow must have them or Connect defaults it to
    ``agentTransfer``, which blocks queue and phone-number associations.
    ``setdefault`` leaves an already-complete exported payload untouched.
    """
    if not isinstance(content, dict):
        return content
    metadata = content.get("Metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        content["Metadata"] = metadata
    metadata.setdefault("type", _RESOURCE_TYPE_TO_UI_HINT.get(resource_type_upper, "contactFlow"))
    metadata.setdefault("name", flow_name)
    metadata.setdefault("description", description or "")
    metadata.setdefault("status", status.lower() if isinstance(status, str) else "published")
    body = json.dumps({k: v for k, v in content.items() if k != "Metadata"}, sort_keys=True, separators=(",", ":"))
    metadata.setdefault("hash", hashlib.sha256(body.encode("utf-8")).hexdigest())
    return content


def _strip_view_readonly(content: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only writable view keys; ``Template`` must be sent as a JSON string.

    View ``Actions`` are the list of action NAMES the template exposes
    (strings); anything else in the list is DescribeView output and rejected.
    """
    cleaned = {k: copy.deepcopy(content[k]) for k in _VIEW_WRITABLE_KEYS if k in content}
    template = cleaned.get("Template", {})
    cleaned["Template"] = template if isinstance(template, str) else json.dumps(template)
    actions = cleaned.get("Actions") or []
    cleaned["Actions"] = [a for a in actions if isinstance(a, str)]
    return cleaned


def _dedupe_documents(documents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Last document per (type, name) wins - avoids importing a resource twice in one batch."""
    unique: Dict[str, Dict[str, Any]] = {}
    for document in documents:
        key = f"{document['resource_type']}:{document['resource_name']}"
        if key in unique:
            logger.warning(
                "Duplicate document for %s (%s and %s); the later one wins",
                key,
                unique[key].get("source"),
                document.get("source"),
            )
        unique[key] = document
    return list(unique.values())


def _order_for_import(documents: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Dedupe, index source IDs in the resolver and return the topological import order."""
    from dependency_graph import _order_documents

    unique = _dedupe_documents(documents)
    if _RESOLVER is not None:
        _RESOLVER.register_source_resources(unique)
    return _order_documents(unique, _RESOLVER)


# ==========================================================================
# Unresolved references and Data Table stripping
# ==========================================================================
def _data_table_block_ids(content: Dict[str, Any], dummy_values: List[str]) -> List[str]:
    """Identifiers of actions whose ``DataTableId`` (or other data-table parameter) is a dummy."""
    if not dummy_values:
        return []
    wanted = {v.split(":", 1)[0] for v in dummy_values}
    found: List[str] = []
    for action in content.get("Actions") or []:
        params = action.get("Parameters") if isinstance(action, dict) else None
        if not isinstance(params, dict):
            continue
        for key, value in params.items():
            if _DATA_TABLE_KEY.search(key) and isinstance(value, str) and value.split(":", 1)[0] in wanted:
                found.append(action.get("Identifier"))
                break
    return [i for i in found if i]


def _rewire_after_strip(content: Dict[str, Any], removed: Dict[str, Optional[str]]) -> int:
    """Point transitions into removed blocks at each removed block's ``NextAction``.

    A removed block with no ``NextAction`` (a terminal lookup) sends its
    callers to the error branch target of that block if any, else they keep
    their own error path - Connect rejects a dangling ``NextAction``, so the
    reference is dropped rather than left pointing at nothing.
    """

    def target_for(identifier: str) -> Optional[str]:
        seen = set()
        while identifier in removed and identifier not in seen:
            seen.add(identifier)
            nxt = removed[identifier]
            if nxt is None:
                return None
            identifier = nxt
        return identifier

    rewired = 0
    for action in content.get("Actions") or []:
        transitions = action.get("Transitions") if isinstance(action, dict) else None
        if not isinstance(transitions, dict):
            continue
        if transitions.get("NextAction") in removed:
            new_target = target_for(transitions["NextAction"])
            if new_target:
                transitions["NextAction"] = new_target
            else:
                transitions.pop("NextAction")
            rewired += 1
        for branch_key in ("Errors", "Conditions"):
            branches = transitions.get(branch_key) or []
            for branch in list(branches):
                if isinstance(branch, dict) and branch.get("NextAction") in removed:
                    new_target = target_for(branch["NextAction"])
                    if new_target:
                        branch["NextAction"] = new_target
                    else:
                        branches.remove(branch)
                    rewired += 1
    if content.get("StartAction") in removed:
        content["StartAction"] = target_for(content["StartAction"]) or content["StartAction"]
    return rewired


def _strip_data_table_blocks(content: Dict[str, Any], report: Dict[str, Any], name: str) -> Dict[str, Any]:
    """Drop Data Table blocks the target cannot satisfy (``STRIP_DATA_TABLE_BLOCKS=true``).

    A lookup against a dummy DataTableId fails at runtime for every contact;
    removing the block (and rewiring around it) lets the rest of the flow
    import and work while the table is created. The removed dummies are
    dropped from the report so they no longer defer the import.
    """
    dummies = [d["value"] for d in report.get("dummies", []) if d.get("token") == "data_table"]
    identifiers = _data_table_block_ids(content, dummies)
    if not identifiers:
        return content
    stripped = copy.deepcopy(content)
    removed: Dict[str, Optional[str]] = {}
    kept = []
    for action in stripped.get("Actions") or []:
        if isinstance(action, dict) and action.get("Identifier") in identifiers:
            removed[action["Identifier"]] = (action.get("Transitions") or {}).get("NextAction")
        else:
            kept.append(action)
    stripped["Actions"] = kept
    rewired = _rewire_after_strip(stripped, removed)
    action_meta = (stripped.get("Metadata") or {}).get("ActionMetadata")
    if isinstance(action_meta, dict):
        for identifier in removed:
            action_meta.pop(identifier, None)
    report["dummies"] = [d for d in report.get("dummies", []) if d.get("token") != "data_table"]
    logger.warning(
        "%s: stripped %s Data Table block(s) with unresolvable DataTableId %s (%s transition(s) rewired)",
        name,
        len(removed),
        sorted(removed),
        rewired,
    )
    report.setdefault("warnings", []).append(f"data table blocks stripped: {sorted(removed)}")
    return stripped


def _check_unresolved(document: Dict[str, Any], resolved: Dict[str, Any], pass_num: int, max_passes: int) -> None:
    """Defer, fail or allow a document with unresolved references.

    * ``FORCE_IMPORT_WITH_DUMMIES=true`` -> import with dummies (WARNING);
    * pass < max_passes -> raise a *deferred* ``FlowValidationError``: the
      batch retries it next pass, when its dependency may exist;
    * final pass -> raise a terminal ``FlowValidationError`` listing them.
    """
    from event_handlers import _find_unresolved  # lazy: event_handlers imports this module

    unresolved = _find_unresolved(resolved["content"], resolved["replacements"], resolved["report"])
    if not unresolved:
        return
    name = document["resource_name"]
    summary = sorted({f"{u.get('token', 'placeholder')}:{u.get('key', u.get('placeholder'))}" for u in unresolved})
    if _env_flag(os.environ.get("FORCE_IMPORT_WITH_DUMMIES"), False):
        logger.warning(
            "FORCE_IMPORT_WITH_DUMMIES: importing %s (pass %d) with %s dummy reference(s): %s",
            name,
            pass_num,
            len(unresolved),
            summary,
        )
        return
    error = FlowValidationError(f"{name}: {len(unresolved)} unresolved reference(s): {summary}")
    error.unresolved = unresolved  # type: ignore[attr-defined]
    error.deferred = pass_num < max_passes  # type: ignore[attr-defined]
    raise error


# ==========================================================================
# Phase 1: stubs
# ==========================================================================
def _stub_contact_flow(document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
    """Phase-1 stub for a flow, created with the document's SPECIFIC type.

    UI hints are seeded here (they belong to ``flow_importer``); creation,
    the type-scoped lookup and duplicate handling are
    ``StubBuilderMixin._autocreate_contact_flow_stub``. The lookup passes the
    real ContactFlowType so an ``AGENT_HOLD`` stub is never skipped because a
    same-named ``CONTACT_FLOW`` exists.
    """
    name, flow_type = document["resource_name"], document["type"]
    stub = _RESOLVER._build_stub_for_document(document)["content"]
    stub = _seed_content_metadata_ui_hints(stub, name, flow_type, _RESOLVER._build_provenance_description(document))
    return _RESOLVER._autocreate_contact_flow_stub(document, pass_num, content=stub)


def _stub_module(document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
    """Phase-1 stub for a module (real Settings when valid) - see ``_autocreate_contact_flow_module_stub``."""
    return _RESOLVER._autocreate_contact_flow_module_stub(document, pass_num)


def _stub_view(document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
    """Phase-1 stub for a view (real action names) - see ``_autocreate_view_stub``."""
    return _RESOLVER._autocreate_view_stub(document, pass_num)


def _ensure_stub(document: Dict[str, Any], pass_num: int = 1) -> Dict[str, Any]:
    """Phase-1 dispatcher. Only ever called on pass 1 (see ``event_handlers``).

    Re-stubbing on a later pass would overwrite real content a previous pass
    imported successfully - the guard lives with the caller's ``pass_num``.
    """
    stubbers = {"contact_flow": _stub_contact_flow, "contact_flow_module": _stub_module, "view": _stub_view}
    stub = stubbers[document["resource_type"]](document, pass_num)
    if stub.get("status") == "stub_created":
        _mark_created(stub.get("id"))
    return stub


# ==========================================================================
# Phase 2: content
# ==========================================================================
def _register_imported(document: Dict[str, Any], summary: Dict[str, Any]) -> None:
    """Make the imported resource resolvable and persist the source -> target flow mapping."""
    token = document["resource_type"]
    flow_type = document["type"] if token == "contact_flow" else None
    _RESOLVER.register_created_resource(
        token, document["resource_name"], summary.get("Id"), summary.get("Arn"), flow_type
    )
    if token == "contact_flow" and document.get("source_resource_id") and summary.get("Arn"):
        _RESOLVER.write_flow_mapping(document["source_resource_id"], summary["Arn"])


def _resolve_for_import(document: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve one document exactly as the import will (shape checks, Data Table stripping); writes nothing.

    Shared by the import and ``plan_documents`` so a plan reports the same
    unresolved references the import would defer or fail on.
    """
    name, resource_type = document["resource_name"], document["resource_type"]
    if resource_type == "contact_flow" and _RESOLVER._is_module_content(document.get("content")):
        # A module export filed under contact-flows: CreateContactFlow would
        # reject EndFlowModuleExecution with a message that names no block.
        raise FlowValidationError(f"{name}: content is module content (EndFlowModuleExecution) - wrong folder?")
    if resource_type == "contact_flow_module" and not _RESOLVER._is_module_structure(document):
        raise FlowValidationError(f"{name}: not a module document (type {document.get('type')})")
    resolved = _RESOLVER.resolve_document(document)
    if resource_type == "contact_flow" and _env_flag(os.environ.get("STRIP_DATA_TABLE_BLOCKS"), False):
        resolved["content"] = _strip_data_table_blocks(resolved["content"], resolved["report"], name)
    return resolved


def _write_payload(document: Dict[str, Any], resolved: Dict[str, Any]) -> Dict[str, Any]:
    """What a create / update would send: ``{"content", "settings"?, "external"?, "description"?}``.

    Flows get their UI hints seeded, modules the validator pre-flight, views
    the write shape - so the unchanged comparison sees exactly the payload.
    """
    name, resource_type = document["resource_name"], document["resource_type"]
    if resource_type == "contact_flow":
        content = _seed_content_metadata_ui_hints(
            resolved["content"], name, document["type"], document.get("description", "")
        )
        return {"content": content}
    if resource_type == "contact_flow_module":
        return {
            "content": _RESOLVER._preflight_module_content(name, resolved["content"], resolved["settings"]),
            "settings": resolved["settings"],
            "external": resolved["external"],
            "description": document.get("description") or "",
        }
    return {"content": _strip_view_readonly(resolved["content"])}


def _upsert_connect_flow(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Resolve and create/update one contact flow (lookup scoped to its real type).

    Args:
        document: normalised flow document (specific ``type``).
        pass_num: current pass of the batch (logged, decides deferral).
        max_passes: pass budget; unresolved references are terminal on the last pass.

    Returns:
        Result row with ``status`` ``created``, ``updated`` or ``unchanged``.

    Raises:
        FlowValidationError: unresolved references (``deferred`` set) or type conflict.
    """
    name, flow_type = document["resource_name"], document["type"]
    resolved = _resolve_for_import(document)
    _check_unresolved(document, resolved, pass_num, max_passes)
    payload = _write_payload(document, resolved)
    content = payload["content"]
    existing = _CONNECT_CLIENT.get_flow_by_name(name, flow_type)
    if existing is None or existing.get("ContactFlowType") not in (None, flow_type):
        summary = _CONNECT_CLIENT.create_flow(name, flow_type, content, document.get("description", ""))
        if not summary.get("Duplicate"):
            _mark_created(summary.get("Id"))
            _register_imported(document, summary)
            return _result(
                document,
                "created",
                id=summary.get("Id"),
                arn=summary.get("Arn"),
                report=resolved["report"],
                created_this_run=True,
            )
        existing = summary
    outcome = _overwrite(document, existing, payload)
    _register_imported(document, existing)
    return _result(
        document,
        outcome.pop("status"),
        id=existing.get("Id"),
        arn=existing.get("Arn"),
        report=resolved["report"],
        content=content,
        **outcome,
    )


def _upsert_module(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Resolve and create/update one module; Settings re-applied, validator errors handled.

    On a validator rejection the module processor dumps the payload (when
    enabled) and, with ``STRIP_MODULE_INVALID_BLOCKS=true``, retries ONCE
    with the offending blocks removed.

        Args:
            document: normalised module document (``module_settings`` outside content).
            pass_num: current pass of the batch.
            max_passes: pass budget.

        Returns:
            Result row with ``status`` ``created``, ``updated`` or ``unchanged``.
    """
    name = document["resource_name"]
    resolved = _resolve_for_import(document)
    _check_unresolved(document, resolved, pass_num, max_passes)
    payload = _write_payload(document, resolved)
    content, settings, external = payload["content"], payload["settings"], payload["external"]
    existing = _CONNECT_CLIENT.get_module_by_name(name)
    if existing is None:
        try:
            summary = _CONNECT_CLIENT.create_module(
                name,
                document.get("description", ""),
                content,
                settings=settings,
                external_invocation_configuration=external,
            )
        except ClientError as exc:
            retry = _RESOLVER._handle_module_validation_error(name, content, exc)
            if retry is None:
                raise
            content = retry
            summary = _CONNECT_CLIENT.create_module(
                name,
                document.get("description", ""),
                content,
                settings=settings,
                external_invocation_configuration=external,
            )
        if not summary.get("Duplicate"):
            _mark_created(summary.get("Id"))
            _register_imported(document, summary)
            return _result(
                document,
                "created",
                id=summary.get("Id"),
                arn=summary.get("Arn"),
                report=resolved["report"],
                created_this_run=True,
            )
        existing = summary
    outcome = _overwrite(document, existing, payload)
    if outcome["status"] == "updated":
        logger.info("Module %s interface: %s", name, _RESOLVER._module_interface(settings))
    _register_imported(document, existing)
    return _result(
        document,
        outcome.pop("status"),
        id=existing.get("Id"),
        arn=existing.get("Arn"),
        report=resolved["report"],
        **outcome,
    )


def _upsert_view(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Resolve and create/update one view (read-only keys stripped, published).

    Args:
        document: normalised view document.
        pass_num: current pass of the batch.
        max_passes: pass budget.

    Returns:
        Result row with ``status`` ``created``, ``updated`` or ``unchanged``.
    """
    name = document["resource_name"]
    resolved = _resolve_for_import(document)
    _check_unresolved(document, resolved, pass_num, max_passes)
    payload = _write_payload(document, resolved)
    existing = _CONNECT_CLIENT.get_view_by_name(name)
    if existing is None:
        summary = _CONNECT_CLIENT.create_view(name, document.get("description", ""), payload["content"])
        if not summary.get("Duplicate"):
            _mark_created(summary.get("Id"))
            _register_imported(document, summary)
            return _result(
                document,
                "created",
                id=summary.get("Id"),
                arn=summary.get("Arn"),
                report=resolved["report"],
                created_this_run=True,
            )
        existing = summary
    outcome = _overwrite(document, existing, payload)
    _register_imported(document, existing)
    return _result(
        document,
        outcome.pop("status"),
        id=existing.get("Id"),
        arn=existing.get("Arn"),
        report=resolved["report"],
        **outcome,
    )


# ==========================================================================
# Overwriting an existing resource: current state, unchanged, version, journal
# ==========================================================================
def _mark_created(resource_id: Optional[str]) -> None:
    """Remember a resource this run created (a stub or a real create) - it is never journaled."""
    if resource_id:
        _RUN["created"].add(resource_id)


def _created_this_run(resource_id: Optional[str]) -> bool:
    """True when this run (or this invocation's stub phase) created the resource.

    The resolver's stub record is consulted too, so a stub created through
    ``_stub_*`` directly is recognised as well as one created by ``_ensure_stub``.
    """
    if not resource_id:
        return False
    if resource_id in _RUN["created"]:
        return True
    stubs = getattr(_RESOLVER, "_stubs", None) or []
    return any(s.get("id") == resource_id and s.get("status") == "stub_created" for s in stubs)


def _describe_current(resource_type: str, resource_id: str) -> Dict[str, Any]:
    """Current state of a target resource (Describe*; flow / module ``Content`` parsed)."""
    if resource_type == "contact_flow":
        return _CONNECT_CLIENT.describe_flow(resource_id)
    if resource_type == "contact_flow_module":
        return _CONNECT_CLIENT.describe_module(resource_id)
    return _CONNECT_CLIENT.describe_view(resource_id)


def _read_current_state(document: Dict[str, Any], resource_id: str) -> Optional[Dict[str, Any]]:
    """Current state before an overwrite; None when unreadable and no rollback depends on it.

    With the journal on, an overwrite whose previous state cannot be read
    could never be rolled back, so the resource is failed instead of
    overwritten (the run then rolls back what it already changed).
    """
    name, resource_type = document["resource_name"], document["resource_type"]
    try:
        current = _describe_current(resource_type, resource_id)
    except Exception as exc:  # noqa: BLE001 - decided below: fatal only when journaling
        if _RUN["journal"]:
            raise FlowImportError(
                f"{name}: current state could not be read for rollback ({_error_text(exc)}); not overwritten"
            ) from exc
        logger.warning(
            "%s %s: current state unreadable (%s); updating without the unchanged check",
            resource_type,
            name,
            _error_text(exc),
        )
        return None
    if _RUN["journal"] and current.get("Content") in (None, ""):
        raise FlowImportError(f"{name}: target returned no content to roll back to; not overwritten")
    return current


def _json_value(value: Any) -> Any:
    """Parse a JSON string for comparison; anything else (or unparsable text) as-is."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _same(left: Any, right: Any) -> bool:
    """Canonical-JSON equality (key order and string-vs-object encoding do not matter)."""
    return canonical_json(_json_value(left)) == canonical_json(_json_value(right))


def _is_unchanged(resource_type: str, payload: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """True when the update would change nothing: same content (and Settings / description) and published.

    A target that is only SAVED is never "unchanged": the update publishes
    it. Module Settings are compared only when the payload carries them (an
    update without Settings leaves the target's in place).
    """
    if str(current.get("Status") or "PUBLISHED").upper() != "PUBLISHED":
        return False
    if resource_type == "contact_flow":
        return _same(payload["content"], current.get("Content"))
    if resource_type == "contact_flow_module":
        if not _same(payload["content"], current.get("Content")):
            return False
        if payload.get("settings") and not _same(payload["settings"], current.get("Settings")):
            return False
        description = payload.get("description")
        return not description or description[:500] == (current.get("Description") or "")
    content = current.get("Content") or {}
    current_actions = sorted(a for a in content.get("Actions") or [] if isinstance(a, str))
    return _same(payload["content"].get("Template"), content.get("Template")) and sorted(
        payload["content"].get("Actions") or []
    ) == current_actions


def _version_description(prefix: str) -> str:
    """``<prefix> <change_id>`` restricted to the characters every Create*Version accepts."""
    change_id = _RUN.get("change_id")
    text = f"{prefix} {change_id}" if change_id else prefix
    return _VERSION_DESCRIPTION_UNSAFE.sub("-", text).strip()[:250]


def _version_before_update(resource_type: str, resource_id: str, name: str) -> Optional[int]:
    """Best-effort immutable version of the current content (``CREATE_VERSION_BEFORE_UPDATE``).

    Any failure (version quota, missing permission, a flow that was never
    published) is a WARNING: the journal, not this version, is what a
    rollback uses; the version is the operator's manual way back.
    """
    if not _env_flag(os.environ.get("CREATE_VERSION_BEFORE_UPDATE"), True):
        return None
    try:
        return _CONNECT_CLIENT.create_version(resource_type, resource_id, _version_description("Before promotion"))
    except Exception as exc:  # noqa: BLE001 - a snapshot version is best-effort
        logger.warning(
            "%s %s: version before update not created (%s); updating anyway", resource_type, name, _error_text(exc)
        )
        return None


def _journal_previous_state(
    document: Dict[str, Any],
    existing: Dict[str, Any],
    current: Dict[str, Any],
    payload: Dict[str, Any],
    previous_version: Optional[int],
) -> None:
    """Record what an overwrite replaces (once per resource: the first snapshot is the pre-run state)."""
    resource_id = existing["Id"]
    if resource_id in _RUN["journaled"]:
        return
    resource_type = document["resource_type"]
    entry: Dict[str, Any] = {
        "resource_type": resource_type,
        "resource_name": document["resource_name"],
        "type": document.get("type"),
        "id": resource_id,
        "arn": existing.get("Arn"),
        "previous_version": previous_version,
        "previous_status": str(current.get("Status") or "PUBLISHED").upper(),
        "content": copy.deepcopy(current.get("Content")),
    }
    if resource_type == "contact_flow_module":
        entry["settings"] = current.get("Settings")
        # Connect rejects an empty module description, so only a real one can be put back.
        if payload.get("description") and current.get("Description"):
            entry["description"] = current["Description"]
    elif resource_type == "view":
        content = current.get("Content") or {}
        template = content.get("Template")
        entry["content"] = {
            "Template": template if isinstance(template, str) else json.dumps(template or {}),
            "Actions": [a for a in content.get("Actions") or [] if isinstance(a, str)],
        }
    _JOURNAL.append(entry)
    _RUN["journaled"].add(resource_id)
    logger.info("Journaled %s %s (%s) before overwrite", resource_type, document["resource_name"], resource_id)


def _write_update(document: Dict[str, Any], resource_id: str, payload: Dict[str, Any]) -> None:
    """The update call(s) for one resource; module validator errors get the one stripped retry."""
    name, resource_type = document["resource_name"], document["resource_type"]
    if resource_type == "contact_flow":
        _CONNECT_CLIENT.update_flow_content(resource_id, payload["content"])
        return
    if resource_type == "view":
        _CONNECT_CLIENT.update_view_content(resource_id, payload["content"])
        return
    content, settings = payload["content"], payload["settings"]
    try:
        _CONNECT_CLIENT.update_module_content(resource_id, content, settings=settings)
    except ClientError as exc:
        retry = _RESOLVER._handle_module_validation_error(name, content, exc)
        if retry is None:
            raise
        _CONNECT_CLIENT.update_module_content(resource_id, retry, settings=settings)
    if payload.get("description"):
        _CONNECT_CLIENT.update_module_metadata(resource_id, description=payload["description"])


def _overwrite(document: Dict[str, Any], existing: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Update an existing resource; returns ``{"status": "updated" | "unchanged", "created_this_run", ...}``.

    Resources created in this run (phase-1 stubs) are overwritten directly.
    Pre-existing ones are read first: equal content -> ``unchanged`` and no
    write at all; otherwise a best-effort version, a journal entry (when the
    journal is on), then the update. ``previous_version`` is returned when a
    version was created.
    """
    resource_id = existing["Id"]
    created = _created_this_run(resource_id)
    outcome: Dict[str, Any] = {"created_this_run": created}
    if not created:
        current = _read_current_state(document, resource_id)
        if current is not None and _is_unchanged(document["resource_type"], payload, current):
            logger.info("%s %s unchanged in target; not updated", document["resource_type"], document["resource_name"])
            return dict(outcome, status="unchanged")
        version = _version_before_update(document["resource_type"], resource_id, document["resource_name"])
        if version is not None:
            outcome["previous_version"] = version
        if _RUN["journal"] and current is not None:
            _journal_previous_state(document, existing, current, payload, version)
    _write_update(document, resource_id, payload)
    return dict(outcome, status="updated")


def _restore_entry(entry: Dict[str, Any]) -> None:
    """Write one journal entry's previous state back with the update APIs (raises on failure)."""
    if _CONNECT_CLIENT is None:
        raise RuntimeError("flow_importer clients not initialised")
    resource_type, resource_id = entry["resource_type"], entry["id"]
    if resource_type == "contact_flow":
        _CONNECT_CLIENT.update_flow_content(resource_id, entry["content"])
    elif resource_type == "contact_flow_module":
        _CONNECT_CLIENT.update_module_content(resource_id, entry["content"], settings=entry.get("settings"))
        if entry.get("description"):
            _CONNECT_CLIENT.update_module_metadata(resource_id, description=entry["description"])
    else:
        # Always PUBLISHED: a SAVED restore would leave the imported template live in $LATEST.
        _CONNECT_CLIENT.update_view_content(resource_id, entry["content"], status="PUBLISHED")


# ==========================================================================
# Plan (read-only)
# ==========================================================================
def _document_key(document: Dict[str, Any]) -> str:
    """``<resource_type>:<type>:<name>`` - flows are unique per type, so the type is part of the key."""
    return f"{document['resource_type']}:{document.get('type')}:{document['resource_name']}"


def _copy_state(value: Any) -> Any:
    """Deep copy for a resolver snapshot; an uncopyable value is kept by reference."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - a snapshot must never fail the plan
        return value


def _snapshot_resolver() -> Dict[str, Any]:
    """Every resolver attribute (caches, maps, reports, stub record) except the clients it holds."""
    return {
        key: value if key in _RESOLVER_CLIENT_ATTRIBUTES else _copy_state(value)
        for key, value in vars(_RESOLVER).items()
    }


def _restore_resolver(snapshot: Dict[str, Any]) -> None:
    """Put the resolver back exactly as ``_snapshot_resolver`` found it (attributes added since are dropped)."""
    state = vars(_RESOLVER)
    for key in [k for k in state if k not in snapshot]:
        del state[key]
    state.update(snapshot)


def _find_existing(document: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The target resource a document would update (type-scoped for flows), or None (List* only)."""
    name, resource_type = document["resource_name"], document["resource_type"]
    if resource_type == "contact_flow":
        existing = _CONNECT_CLIENT.get_flow_by_name(name, document["type"])
        if existing is not None and existing.get("ContactFlowType") not in (None, document["type"]):
            return None
        return existing
    if resource_type == "contact_flow_module":
        return _CONNECT_CLIENT.get_module_by_name(name)
    return _CONNECT_CLIENT.get_view_by_name(name)


def _register_planned_member(document: Dict[str, Any]) -> None:
    """Make a set member that does not exist yet resolvable with a synthetic ARN (plan only).

    The apply run creates it (stub first), so for the plan it is no
    unresolved reference. ``_restore_resolver`` removes the synthetic entry.
    """
    resource_type, name = document["resource_type"], document["resource_name"]
    synthetic_id = str(uuid.uuid5(_PLAN_NAMESPACE, f"{_RESOLVER.instance_id}/{_document_key(document)}"))
    arn = f"{_RESOLVER._get_instance_arn()}/{_ARN_SEGMENTS[resource_type]}/{synthetic_id}"
    flow_type = document["type"] if resource_type == "contact_flow" else None
    _RESOLVER.register_created_resource(resource_type, name, synthetic_id, arn, flow_type)


def _plan_unresolved(resolved: Dict[str, Any]) -> List[Dict[str, Any]]:
    """``[{"token", "key", "reason"}]`` with DECODED keys - the same verdict ``_check_unresolved`` reaches."""
    from event_handlers import _find_unresolved  # lazy: event_handlers imports this module

    rows: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, Any]] = set()
    for item in _find_unresolved(resolved["content"], resolved["replacements"], resolved["report"]):
        token, key = item.get("token"), item.get("key")
        if not token and item.get("placeholder"):
            parsed = _RESOLVER._parse_placeholder(item["placeholder"])
            if parsed:
                token, key = parsed[0], decode_key(parsed[1]) or parsed[2]
            else:
                key = item["placeholder"]
        identity = (token or "unknown", key)
        if identity in seen:
            continue
        seen.add(identity)
        rows.append({"token": token or "unknown", "key": key, "reason": item.get("reason")})
    return rows


def _action_changes(resource_type: str, payload: Dict[str, Any], current: Dict[str, Any]) -> Dict[str, Any]:
    """Compact diff for approvers: actions added / removed / changed, by ``Identifier``.

    Views have no action Identifiers; their action NAMES are compared
    instead and ``template_changed`` says whether the template differs.
    """
    if resource_type == "view":
        content = current.get("Content") or {}
        new = set(payload["content"].get("Actions") or [])
        old = {a for a in content.get("Actions") or [] if isinstance(a, str)}
        return {
            "actions_added": sorted(new - old),
            "actions_removed": sorted(old - new),
            "actions_changed": [],
            "template_changed": not _same(payload["content"].get("Template"), content.get("Template")),
        }

    def by_identifier(content: Any) -> Dict[str, Any]:
        content = _json_value(content)
        actions = content.get("Actions") if isinstance(content, dict) else None
        return {a["Identifier"]: a for a in actions or [] if isinstance(a, dict) and a.get("Identifier")}

    new_actions, old_actions = by_identifier(payload["content"]), by_identifier(current.get("Content"))
    return {
        "actions_added": sorted(set(new_actions) - set(old_actions)),
        "actions_removed": sorted(set(old_actions) - set(new_actions)),
        "actions_changed": sorted(
            i for i in set(new_actions) & set(old_actions) if not _same(new_actions[i], old_actions[i])
        ),
    }


def _plan_row(document: Dict[str, Any], existing: Optional[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    """Plan row skeleton; ``error`` in ``extra`` makes it a failed row."""
    row = _result(
        document,
        "failed" if extra.get("error") else "planned",
        action="create" if existing is None else "update",
        unresolved=[],
        warnings=[],
        changes=None,
    )
    if existing is not None:
        row.update(id=existing.get("Id"), arn=existing.get("Arn"))
    row.update(extra)
    return row


def _plan_document(document: Dict[str, Any], existing: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """One plan row: resolve, compare with the target's current state, report - never writes."""
    row = _plan_row(document, existing)
    try:
        resolved = _resolve_for_import(document)
        unresolved = _plan_unresolved(resolved)
        payload = _write_payload(document, resolved)
        warnings = list(resolved["report"].get("warnings") or []) + list(_RESOLVER.report().get("warnings") or [])
        if existing is not None:
            try:
                current = _describe_current(document["resource_type"], existing["Id"])
            except Exception as exc:  # noqa: BLE001 - the plan still shows the update
                warnings.append(f"current state unreadable ({_error_text(exc)}); shown as update")
            else:
                if _is_unchanged(document["resource_type"], payload, current):
                    row["action"] = "unchanged"
                row["changes"] = _action_changes(document["resource_type"], payload, current)
        row.update(unresolved=unresolved, warnings=sorted(set(warnings)))
        if unresolved:
            row["status"] = "failed"
    except Exception as exc:  # noqa: BLE001 - one unplannable document must not hide the rest of the plan
        row.update(status="failed", error=_error_text(exc))
    return row


# ==========================================================================
# Release alias
# ==========================================================================
def _move_alias(row: Dict[str, Any], alias_name: str) -> None:
    """Create a version of one released resource and point the alias at it (raises on failure)."""
    resource_type, resource_id = row["resource_type"], row["id"]
    version = _CONNECT_CLIENT.create_version(resource_type, resource_id, _version_description(f"Release {alias_name}"))
    if version is None:
        raise FlowImportError(f"{resource_type} {row['resource_name']}: Connect returned no version number")
    row["version"] = version
    alias = _CONNECT_CLIENT.find_alias(resource_type, resource_id, alias_name)
    if alias is not None:
        _CONNECT_CLIENT.update_alias(resource_type, resource_id, alias["AliasId"], version)
        row.update(alias_id=alias["AliasId"], previous_version=alias.get("Version"))
    else:
        row["alias_id"] = _CONNECT_CLIENT.create_alias(
            resource_type, resource_id, alias_name, version, _version_description(f"Release {alias_name}")
        )
        row["previous_version"] = None
    row["status"] = "released"
    logger.info(
        "Released %s %s: alias %s -> version %s (was %s)",
        resource_type,
        row["resource_name"],
        alias_name,
        version,
        row.get("previous_version"),
    )


def _revert_alias(row: Dict[str, Any], alias_name: str) -> None:
    """Undo ``_move_alias`` for one row: move the alias back to its previous version.

    An alias this call created is kept: nothing can reference an alias that
    did not exist before the call, so it carries no live traffic, and keeping
    it means the importer never needs a Connect delete permission.
    """
    resource_type, resource_id = row["resource_type"], row["id"]
    try:
        if row.get("previous_version") is None:
            row["note"] = "alias created by this release kept; nothing references it yet"
        else:
            _CONNECT_CLIENT.update_alias(resource_type, resource_id, row["alias_id"], row["previous_version"])
        row["status"] = "release_reverted"
        logger.warning("Release %s reverted for %s %s", alias_name, resource_type, row["resource_name"])
    except Exception as exc:  # noqa: BLE001 - reported; the remaining reverts still run
        row.update(status="release_failed", error=f"revert failed: {_error_text(exc)}")
        logger.error(
            "Release %s could not be reverted for %s %s (alias %s): %s",
            alias_name,
            resource_type,
            row["resource_name"],
            row.get("alias_id"),
            row["error"],
        )


def _push_to_git(document: Dict[str, Any], result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optional push of the imported artifact back to Git (``BITBUCKET_PUSH_ENABLED``). Never raises."""
    if not _env_flag(os.environ.get("BITBUCKET_PUSH_ENABLED"), False):
        return None
    try:
        from git_publisher import push_imported_flow_to_git

        return push_imported_flow_to_git(document, result)
    except Exception as exc:  # noqa: BLE001 - Git is best-effort
        logger.warning("Git push of imported %s failed: %s", document.get("resource_name"), exc)
        return {"success": False, "error": str(exc)}


def _log_import_status(result: Dict[str, Any], pass_num: int) -> None:
    """One structured line per imported resource (Logs Insights friendly), with the pass number."""
    report = result.get("report") or {}
    logger.info(
        "Imported (pass %d): %s %s -> %s",
        pass_num,
        result.get("resource_type"),
        result.get("resource_name"),
        result.get("status"),
        extra={
            "import_status": result.get("status"),
            "resource_name": result.get("resource_name"),
            "pass_num": pass_num,
            "dummies": len(report.get("dummies", [])),
            "warnings": len(report.get("warnings", [])),
        },
    )


def _import_document(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Phase-2 import of one normalised document; raises on failure (the caller decides retry).

    Raises ``FlowValidationError`` with ``deferred=True`` when unresolved
    references may be satisfied by a later pass, and lets Connect errors
    propagate so ``event_handlers`` can record them per key.

        Args:
            document: normalised export document.
            pass_num: current pass (1-based).
            max_passes: total passes of this run.

        Returns:
            The result row (without content), incl. ``pass``, ``created_this_run``,
            ``previous_version`` (when a version was created before the update)
            and optional ``git``. An ``unchanged`` resource is not pushed to Git.
    """
    if _CONNECT_CLIENT is None or _RESOLVER is None:
        raise RuntimeError("flow_importer clients not initialised (lambda_handler._initialize_clients)")
    upserters = {
        "contact_flow": _upsert_connect_flow,
        "contact_flow_module": _upsert_module,
        "view": _upsert_view,
    }
    result = upserters[document["resource_type"]](document, pass_num, max_passes)
    git = _push_to_git(document, result) if result["status"] != "unchanged" else None
    if git is not None:
        result["git"] = git
    result.pop("content", None)
    result["pass"] = pass_num
    _log_import_status(result, pass_num)
    return result
