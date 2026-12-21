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
"""

import copy
import hashlib
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from botocore.exceptions import ClientError

from connect_template import UnsupportedSchemaVersion, schema_version_of
from utils.errors import FlowValidationError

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
    """Install the client singletons used by every function in this module."""
    global _CONNECT_CLIENT, _S3_CLIENT, _RESOLVER
    _CONNECT_CLIENT, _S3_CLIENT, _RESOLVER = connect_client, s3_client, resolver


# ==========================================================================
# Run journal, plan and rollback - the interface event_handlers drives
# ==========================================================================
#: Previous state of every resource this run overwrote (rollback source), oldest first.
_JOURNAL: List[Dict[str, Any]] = []
_RUN: Dict[str, Any] = {"change_id": None, "journal": False}


def begin_run(change_id: Optional[str] = None, journal: bool = False) -> None:
    """Start an import run. ``journal=True`` records each overwrite so ``rollback_changes`` can undo it."""
    _RUN.update({"change_id": change_id, "journal": bool(journal)})
    _JOURNAL.clear()


def journal_size() -> int:
    """Number of overwrites recorded in this run (sizes the rollback time reserve)."""
    return len(_JOURNAL)


def rollback_changes() -> List[Dict[str, Any]]:
    """Restore every resource this run overwrote, newest first. Never raises.

    Returns ``[{"resource_type", "resource_name", "id", "status": "restored" | "restore_failed", "error"?}]``.
    """
    return []


def plan_documents(documents: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Read-only plan for an ordered set of normalised documents - nothing is written anywhere.

    Returns one row per document: ``{"resource_type", "resource_name", "type", "status": "planned",
    "action": "create" | "update" | "unchanged", "unresolved": [...], "warnings": [...],
    "changes": {"actions_added", "actions_removed", "actions_changed"} | None}``. Members of the set
    that do not exist in the target yet count as resolvable (the apply run creates them).
    """
    raise NotImplementedError("plan_documents")


def publish_release(alias_name: str, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Point alias ``alias_name`` of every flow / module in ``results`` at a new version. Never raises.

    Called only after an apply run finished without failures. Returns
    ``[{"resource_type", "resource_name", "version", "alias_id", "status": "released" | "release_failed" |
    "release_reverted", "error"?}]``; a failure moves every alias this call already moved back.
    """
    return []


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
    return stubbers[document["resource_type"]](document, pass_num)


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


def _upsert_connect_flow(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Resolve and create/update one contact flow (lookup scoped to its real type).

    Args:
        document: normalised flow document (specific ``type``).
        pass_num: current pass of the batch (logged, decides deferral).
        max_passes: pass budget; unresolved references are terminal on the last pass.

    Returns:
        Result row with ``status`` ``created`` or ``updated``.

    Raises:
        FlowValidationError: unresolved references (``deferred`` set) or type conflict.
    """
    name, flow_type = document["resource_name"], document["type"]
    if _RESOLVER._is_module_content(document.get("content")):
        # A module export filed under contact-flows: CreateContactFlow would
        # reject EndFlowModuleExecution with a message that names no block.
        raise FlowValidationError(f"{name}: content is module content (EndFlowModuleExecution) - wrong folder?")
    resolved = _RESOLVER.resolve_document(document)
    content = resolved["content"]
    if _env_flag(os.environ.get("STRIP_DATA_TABLE_BLOCKS"), False):
        content = _strip_data_table_blocks(content, resolved["report"], name)
        resolved["content"] = content
    _check_unresolved(document, resolved, pass_num, max_passes)
    content = _seed_content_metadata_ui_hints(content, name, flow_type, document.get("description", ""))
    existing = _CONNECT_CLIENT.get_flow_by_name(name, flow_type)
    if existing is None or existing.get("ContactFlowType") not in (None, flow_type):
        summary = _CONNECT_CLIENT.create_flow(name, flow_type, content, document.get("description", ""))
        if not summary.get("Duplicate"):
            _register_imported(document, summary)
            return _result(document, "created", id=summary.get("Id"), arn=summary.get("Arn"), report=resolved["report"])
        existing = summary
    _CONNECT_CLIENT.update_flow_content(existing["Id"], content)
    _register_imported(document, existing)
    return _result(
        document,
        "updated",
        id=existing.get("Id"),
        arn=existing.get("Arn"),
        report=resolved["report"],
        content=content,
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
            Result row with ``status`` ``created`` or ``updated``.
    """
    name = document["resource_name"]
    if not _RESOLVER._is_module_structure(document):
        raise FlowValidationError(f"{name}: not a module document (type {document.get('type')})")
    resolved = _RESOLVER.resolve_document(document)
    _check_unresolved(document, resolved, pass_num, max_passes)
    content = _RESOLVER._preflight_module_content(name, resolved["content"], resolved["settings"])
    settings, external = resolved["settings"], resolved["external"]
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
            _register_imported(document, summary)
            return _result(document, "created", id=summary.get("Id"), arn=summary.get("Arn"), report=resolved["report"])
        existing = summary
    try:
        _CONNECT_CLIENT.update_module_content(existing["Id"], content, settings=settings)
    except ClientError as exc:
        retry = _RESOLVER._handle_module_validation_error(name, content, exc)
        if retry is None:
            raise
        content = retry
        _CONNECT_CLIENT.update_module_content(existing["Id"], content, settings=settings)
    if document.get("description"):
        _CONNECT_CLIENT.update_module_metadata(existing["Id"], description=document["description"])
    logger.info("Module %s interface: %s", name, _RESOLVER._module_interface(settings))
    _register_imported(document, existing)
    return _result(document, "updated", id=existing.get("Id"), arn=existing.get("Arn"), report=resolved["report"])


def _upsert_view(document: Dict[str, Any], pass_num: int = 1, max_passes: int = 1) -> Dict[str, Any]:
    """Resolve and create/update one view (read-only keys stripped, published).

    Args:
        document: normalised view document.
        pass_num: current pass of the batch.
        max_passes: pass budget.

    Returns:
        Result row with ``status`` ``created`` or ``updated``.
    """
    name = document["resource_name"]
    resolved = _RESOLVER.resolve_document(document)
    _check_unresolved(document, resolved, pass_num, max_passes)
    content = _strip_view_readonly(resolved["content"])
    existing = _CONNECT_CLIENT.get_view_by_name(name)
    if existing is None:
        summary = _CONNECT_CLIENT.create_view(name, document.get("description", ""), content)
        if not summary.get("Duplicate"):
            _register_imported(document, summary)
            return _result(document, "created", id=summary.get("Id"), arn=summary.get("Arn"), report=resolved["report"])
        existing = summary
    _CONNECT_CLIENT.update_view_content(existing["Id"], content)
    _register_imported(document, existing)
    return _result(document, "updated", id=existing.get("Id"), arn=existing.get("Arn"), report=resolved["report"])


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
            The result row (without content), incl. ``pass`` and optional ``git``.
    """
    if _CONNECT_CLIENT is None or _RESOLVER is None:
        raise RuntimeError("flow_importer clients not initialised (lambda_handler._initialize_clients)")
    upserters = {
        "contact_flow": _upsert_connect_flow,
        "contact_flow_module": _upsert_module,
        "view": _upsert_view,
    }
    result = upserters[document["resource_type"]](document, pass_num, max_passes)
    git = _push_to_git(document, result)
    if git is not None:
        result["git"] = git
    result.pop("content", None)
    result["pass"] = pass_num
    _log_import_status(result, pass_num)
    return result
