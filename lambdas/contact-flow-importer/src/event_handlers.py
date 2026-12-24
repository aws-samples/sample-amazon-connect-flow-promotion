# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Event Handlers for Contact Flow Importer

One handler per trigger plus the multi-pass batch loop:

* **S3 ObjectCreated** (``Records[0].s3``) - import exactly the object(s) in
  the event, unless a newer save of the same resource is already there.
* **EventBridge schedule** (``action == "batch_import"``) - import every
  resource under a prefix.
* **API Gateway / manual** (``flow_names`` or ``keys``) - import the named
  resources (newest export of each) or exactly the given object keys.

A batch is NOT a single loop over keys. Flow A can reference flow B that has
not been imported yet, so every handler runs up to ``max_passes`` (default 5)
sweeps over the pending keys:

1. **Stub creation only on ``ctx.pass_num == 1``** - re-stubbing on a later
   pass would overwrite real content an earlier pass imported.
2. **A key failure is terminal only when ``ctx.pass_num == ctx.max_passes``** -
   earlier failures are expected (a dependency is still missing) and are
   retried on the next pass, not reported.
3. **No-progress short-circuit** - a pass that imports zero additional keys
   stops the loop (``_record_no_progress``); continuing cannot help and burns
   Lambda time.
4. Every import / stub / failure line carries the pass number
   (``"Imported (pass %d): %s"``), otherwise the retry behaviour is
   undebuggable in CloudWatch.

Around the passes (``flow_importer`` provides the primitives):

* **Plan** (``mode=plan``) - load and order the documents, then
  ``flow_importer.plan_documents``; nothing is written, archived or notified.
* **Unpublished guard** - templates whose source status is ``SAVED`` are
  skipped unless ``IMPORT_UNPUBLISHED=true`` (environment only: the promotion
  role can invoke the importer, so a request flag would let any invoker
  bypass it).
* **Preflight** (API apply, ``PREFLIGHT``) - a plan of the whole set before
  any stub; unresolved references fail every resource and nothing is changed.
* **Rollback** (API apply, ``rollback_on_failure``) - overwrites are
  journaled; a run that ends with a failure or out of time restores them via
  ``flow_importer.rollback_changes``. Batch and S3 runs never roll back.
* **Release** (``RELEASE_ALIAS_NAME``) - after a fully successful apply, the
  alias of every imported flow / module moves to a new version.
* **Archive** (``ARCHIVE_AFTER_IMPORT``, default false) - imported keys and
  every older version of the same resource leave the prefix, so a later run
  can never pick an older save. Never after a rollback, never in plan mode,
  never under ``PLAN_PREFIX``.
* **Metrics** - one EMF record per apply invocation (``emf_metrics``).

Response: ``{"statusCode": 200|207|400|404|500, "body": {...}}``. 200 = nothing
failed, skipped or rolled back; 207 = partial; 404 = no requested resource
was found; 400 = invalid request.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import unquote_plus

import connect_template
import emf_metrics
import flow_importer
from dependency_graph import _dependants_of
from sns_notifier import _notify_batch_results
from utils.errors import FlowNotFoundError, FlowValidationError

logger = logging.getLogger(__name__)

_FOLDERS = ("contact-flow-modules", "views", "contact-flows")
_EXPORT_ROOT = "connect-exports"
_DEFAULT_PLAN_PREFIX = "plans"
_DEFAULT_MAX_PASSES = 5
_DEFAULT_MAX_FLOWS = 100
_MAX_FLOWS_CEILING = 500
_TRUTHY = ("true", "1", "yes", "on")
_FALSY = ("false", "0", "no", "off")
_MODES = ("apply", "plan")
#: Statuses of a resource whose content is in the target after the run.
_IMPORTED_STATUSES = ("created", "updated")
_SUCCESS_STATUSES = ("created", "updated", "unchanged")
_PLACEHOLDER_RE = re.compile(r"\$\{[A-Za-z0-9_]+\}")
_ZERO_FLOW_ARN_FRAGMENT = "/contact-flow/00000000-0000-0000-0000-000000000000"
#: Unresolved types a wider (batch) import can satisfy.
_BATCH_RESOLVABLE_TYPES = ("contact_flow", "contact_flow_module", "view")
#: Stop starting new imports when less than this much Lambda time is left;
#: an import cut off mid-way leaves a stub, which is worse than not starting.
_SAFETY_MARGIN_SECONDS = 30.0
#: Extra time kept per journaled overwrite (plus one) so a rollback always finishes before the timeout.
_ROLLBACK_SECONDS_PER_CHANGE = 2.0
_DEADLINE: Optional[float] = None
_SOURCE_ENV_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_KEY_LENGTH = 1024  # S3 object key limit
_MAX_CHANGE_ID_LENGTH = 128
_NOT_FOUND_REASON = "no export found"
_UNPUBLISHED_REASON = "unpublished in source (status SAVED); set IMPORT_UNPUBLISHED=true on the importer to allow"
_KEPT_NOTE = "kept: created by this run; restored resources no longer reference it"


@dataclass
class _FlowMeta:
    """One S3 key of the batch: its normalised document, or why it could not be loaded."""

    key: str
    document: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    stub: Optional[Dict[str, Any]] = None
    attempts: int = 0


@dataclass
class _PassContext:
    """State of one multi-pass run over a set of keys.

    ``pending`` keeps the topological order computed once from all
    documents; each pass walks it and removes what imported.
    """

    bucket: str
    source_env: str
    pass_num: int
    max_passes: int
    results: List[Dict[str, Any]] = field(default_factory=list)
    failures: List[Dict[str, Any]] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    meta: Dict[str, _FlowMeta] = field(default_factory=dict)
    imported: Set[str] = field(default_factory=set)
    deferred: Dict[str, str] = field(default_factory=dict)
    imported_this_pass: int = 0
    stopped_early: bool = False
    trigger: str = "batch"
    change_id: Optional[str] = None
    info: Dict[str, Any] = field(default_factory=dict)
    mode: str = "apply"
    #: Ordered documents and ``resource_type:name`` -> key, for plan rows.
    ordered: List[Dict[str, Any]] = field(default_factory=list)
    doc_keys: Dict[str, str] = field(default_factory=dict)
    journal: bool = False
    time_budget_exhausted: bool = False
    pending_rows: List[Dict[str, Any]] = field(default_factory=list)
    preflight: Optional[Dict[str, Any]] = None
    preflight_error: Optional[str] = None
    rollback_ran: bool = False
    rollback_results: List[Dict[str, Any]] = field(default_factory=list)
    rollback_error: Optional[str] = None
    release: Optional[List[Dict[str, Any]]] = None
    superseded_archived: int = 0


@dataclass
class _ImportRequest:
    """A validated batch / API request."""

    source_env: str
    bucket: str
    mode: str = "apply"
    change_id: Optional[str] = None
    flow_prefix: Optional[str] = None
    flow_names: List[str] = field(default_factory=list)
    keys: Optional[List[str]] = None
    rollback: bool = False


class _RequestError(Exception):
    """An invocation the importer refuses (``status`` 400, or 500 for missing configuration)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


# ==========================================================================
# Helpers
# ==========================================================================
def _response(status: int, body: Dict[str, Any]) -> Dict[str, Any]:
    """Uniform Lambda response; the body always carries the count, result and run-identity keys."""
    for key, default in (
        ("imported", 0),
        ("unchanged", 0),
        ("failed", 0),
        ("skipped", 0),
        ("rolled_back", 0),
        ("results", []),
        ("mode", "apply"),
        ("change_id", None),
        ("trigger", None),
    ):
        body.setdefault(key, default)
    return {"statusCode": status, "body": body}


def _summarise(results: List[Dict[str, Any]]) -> Dict[str, int]:
    """``{imported, unchanged, failed, skipped, rolled_back}`` counts; ``imported`` = created + updated."""
    statuses = [r.get("status") for r in results]
    return {
        "imported": sum(1 for s in statuses if s in _IMPORTED_STATUSES),
        "unchanged": statuses.count("unchanged"),
        "failed": statuses.count("failed"),
        "skipped": statuses.count("skipped"),
        "rolled_back": statuses.count("rolled_back"),
    }


def _status_code(body: Dict[str, Any]) -> int:
    """200 when nothing failed, was skipped, rolled back or failed to release; 207 otherwise."""
    release_failed = any(r.get("status") == "release_failed" for r in body.get("release") or [])
    if body.get("failed") or body.get("skipped") or body.get("rolled_back") or release_failed:
        return 207
    return 200


def _flag(name: str, default: bool) -> bool:
    """Boolean environment flag read at call time (tests and configuration changes apply immediately)."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def _default_bucket() -> Optional[str]:
    """Export bucket from ``S3_BUCKET``; None when unset.

    There is deliberately no derived fallback name: a predictable bucket name
    (prefix + environment) can be registered by anyone, and the importer would
    then read templates from, and write archives to, a bucket it does not own.
    """
    return os.environ.get("S3_BUCKET", "").strip() or None


def _default_prefixes(source_env: str) -> List[str]:
    """Exporter S3 layout: ``connect-exports/{folder}/{source_env}/`` for the three folders.

    Modules first, then views, then flows - listing order only; the import
    order is always the dependency graph's topological order.
    """
    return [f"{_EXPORT_ROOT}/{folder}/{source_env}/" for folder in _FOLDERS]


def _plan_prefix() -> str:
    """Where promote.py delivers plan copies (``PLAN_PREFIX``, default ``plans``)."""
    return os.environ.get("PLAN_PREFIX", "").strip().strip("/") or _DEFAULT_PLAN_PREFIX


def _allowed_roots() -> Tuple[str, str]:
    """Key prefixes a request may name: the export root and the plan prefix."""
    return f"{_EXPORT_ROOT}/", f"{_plan_prefix()}/"


def _is_plan_key(key: str) -> bool:
    """Plan deliveries are read by ``mode=plan`` only; they are never archived or S3-imported."""
    return key.startswith(f"{_plan_prefix()}/")


def _is_ignorable_key(key: str) -> bool:
    """Manifests, archive copies and non-JSON objects are never imported."""
    archive_root = os.environ.get("ARCHIVE_ROOT", "archive").strip("/") or "archive"
    name = key.rsplit("/", 1)[-1].lower()
    return not key.endswith(".json") or name == "manifest.json" or key.startswith(f"{archive_root}/")


def _doc_id(document: Dict[str, Any]) -> str:
    """``resource_type:resource_name`` - the identity documents, plan rows and graph nodes share."""
    return f"{document.get('resource_type')}:{document.get('resource_name')}"


def _ref_summary(refs: List[Dict[str, Any]], with_names: bool = False) -> List[str]:
    """Sorted ``token:key`` strings (optionally ``resource: token:key``) for messages."""
    items = set()
    for ref in refs:
        text = f"{ref.get('token', 'placeholder')}:{ref.get('key', ref.get('placeholder'))}"
        items.add(f"{ref.get('resource_name')}: {text}" if with_names else text)
    return sorted(items)


def _set_deadline(context: Any) -> None:
    """Record the invocation's deadline from the Lambda context (None outside Lambda).

    A five-pass run over 100 flows can approach the 15-minute ceiling; the
    loop checks ``_out_of_time`` before every key so it stops cleanly and the
    remaining keys stay in S3 for the next run instead of being killed
    mid-update.
    """
    global _DEADLINE
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    _DEADLINE = time.monotonic() + remaining() / 1000.0 if callable(remaining) else None


def _time_reserve(ctx: _PassContext) -> float:
    """Seconds that must remain before another key is started.

    A journaled run keeps 2 s per recorded overwrite (plus one for the key
    about to start) on top of the safety margin, so ``rollback_changes`` can
    restore everything before Lambda kills the invocation.
    """
    if not ctx.journal:
        return _SAFETY_MARGIN_SECONDS
    return _SAFETY_MARGIN_SECONDS + _ROLLBACK_SECONDS_PER_CHANGE * (flow_importer.journal_size() + 1)


def _out_of_time(ctx: _PassContext) -> bool:
    """True when the remaining Lambda time is below the reserve.

    Remaining keys are recorded as failed with an explicit reason and
    ``pending: true`` (not archived), listed in ``pending`` so a caller can
    re-invoke for exactly those keys, and the next scheduled batch picks them
    up again.
    """
    if _DEADLINE is None or _DEADLINE - time.monotonic() > _time_reserve(ctx):
        return False
    pending = [k for k in ctx.pending if k not in ctx.imported]
    logger.error(
        "Lambda time budget nearly exhausted in pass %d of %d; %s key(s) left for the next run",
        ctx.pass_num,
        ctx.max_passes,
        len(pending),
    )
    for key in pending:
        meta = ctx.meta[key]
        document = meta.document or {}
        result = flow_importer._result(
            document, "failed", error="time budget exhausted", key=key, pass_num=ctx.pass_num, pending=True
        )
        if key in ctx.deferred:
            result["last_error"] = ctx.deferred[key]
        ctx.results.append(result)
        ctx.failures.append({"key": key, "error": "time budget exhausted", "pass": ctx.pass_num, "terminal": False})
        ctx.pending_rows.append(
            {"resource_type": document.get("resource_type"), "resource_name": document.get("resource_name"), "key": key}
        )
    ctx.pending = []
    ctx.stopped_early = True
    ctx.time_budget_exhausted = True
    return True


def _error_response(status: int, message: str, **extra: Any) -> Dict[str, Any]:
    """Uniform error response - same body keys as a success so callers parse one shape."""
    body: Dict[str, Any] = {"error": message}
    body.update(extra)
    logger.error("Import request rejected (%s): %s", status, message)
    return _response(status, body)


def _find_unresolved(content: Any, replacements: Dict[str, str], report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every reference in one resolved document that did not resolve to a real target resource.

    Two sources: placeholders still present in the content (a token this
    build does not know), and dummies the resolver substituted - visible
    through the replacement map (placeholder -> dummy value) and the report.
    Returns ``[{"placeholder"|"token", "key", "value", "reason"}]``.
    """
    unresolved: List[Dict[str, Any]] = []
    text = json.dumps(content)
    resolver = flow_importer._RESOLVER
    for placeholder in sorted(set(_PLACEHOLDER_RE.findall(text))):
        if resolver is not None and resolver._parse_placeholder(placeholder) is None:
            continue  # foreign ${...} syntax (prompt templates) - not ours
        unresolved.append({"placeholder": placeholder, "reason": "placeholder left unresolved"})
    dummy_values = {d["value"]: d for d in report.get("dummies", [])}
    for placeholder, value in replacements.items():
        base = value.split(":$", 1)[0] if isinstance(value, str) else value
        entry = dummy_values.get(value) or dummy_values.get(base)
        if entry is not None:
            unresolved.append(
                {
                    "placeholder": placeholder,
                    "token": entry["token"],
                    "key": entry["key"],
                    "value": value,
                    "reason": entry.get("reason"),
                }
            )
    seen_values = {u.get("value") for u in unresolved}
    for entry in report.get("dummies", []):
        if entry["value"] not in seen_values:
            unresolved.append(
                {"token": entry["token"], "key": entry["key"], "value": entry["value"], "reason": entry.get("reason")}
            )
    return unresolved


def _extract_unresolved_types(unresolved: List[Dict[str, Any]]) -> List[str]:
    """Sorted resource types (tokens) behind a list of unresolved references.

    Decides the follow-up: flow / module / view gaps can be closed by
    importing more of the batch; queue, prompt or Lambda gaps need the
    resource created in the target (or a mapping) and no re-run helps.
    """
    types = set()
    for item in unresolved or []:
        token = item.get("token")
        if not token and item.get("placeholder") and flow_importer._RESOLVER is not None:
            parsed = flow_importer._RESOLVER._parse_placeholder(item["placeholder"])
            token = parsed[0] if parsed else None
        types.add(token or "unknown")
    return sorted(types)


def _has_dummy_zero_flow_arns(value: Any) -> bool:
    """True when ``value`` (any JSON) references the zero-UUID contact-flow dummy.

    Unresolved FLOW references resolve to ``.../contact-flow/00000000-...``;
    seeing one in a single-file import means a flow it transfers to is not in
    the target yet - the trigger to fall back to a batch import.
    """
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return _ZERO_FLOW_ARN_FRAGMENT in text


# ==========================================================================
# Request validation (trust boundary: anyone allowed to invoke the function)
# ==========================================================================
def _resolve_bucket(requested: Any) -> str:
    """``S3_BUCKET``; a request may repeat it but never name another bucket.

    Reading templates from a caller-chosen bucket would let any invoker
    import content the export pipeline never produced.
    """
    configured = _default_bucket()
    if not configured:
        raise _RequestError(500, "S3_BUCKET is not set")
    if requested not in (None, "") and requested != configured:
        raise _RequestError(400, "bucket not allowed")
    return configured


def _validate_source_env(raw: Any) -> str:
    """Request ``source_env`` (it becomes part of the listing prefixes), default ``SOURCE_ENV``."""
    if raw in (None, ""):
        return os.environ.get("SOURCE_ENV", "dev01").strip() or "dev01"
    if not isinstance(raw, str) or not _SOURCE_ENV_RE.match(raw):
        raise _RequestError(400, "source_env must be 1-64 characters of A-Z a-z 0-9 . _ -")
    return raw


def _validate_mode(raw: Any) -> str:
    """``apply`` (default) or ``plan``."""
    if raw in (None, ""):
        return "apply"
    if raw not in _MODES:
        raise _RequestError(400, f"mode must be one of {list(_MODES)}")
    return raw


def _validate_change_id(raw: Any) -> Optional[str]:
    """Change reference recorded in results, logs, SNS and version descriptions."""
    if raw in (None, ""):
        return None
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise _RequestError(400, "change_id must be a string")
    text = str(raw).strip()
    if len(text) > _MAX_CHANGE_ID_LENGTH or any(ord(c) < 32 for c in text):
        raise _RequestError(400, f"change_id must be at most {_MAX_CHANGE_ID_LENGTH} printable characters")
    return text or None


def _validate_bool(raw: Any, name: str, default: bool) -> bool:
    """JSON boolean (or ``"true"`` / ``"false"``); absent -> ``default``."""
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in _TRUTHY + _FALSY:
        return raw.strip().lower() in _TRUTHY
    raise _RequestError(400, f"{name} must be a boolean")


def _validate_prefix(raw: Any) -> str:
    """``flow_prefix`` must stay under the export root or the plan prefix."""
    roots = _allowed_roots()
    if not isinstance(raw, str) or not raw.startswith(roots) or ".." in raw or len(raw) > _MAX_KEY_LENGTH:
        raise _RequestError(400, f"flow_prefix must start with {' or '.join(roots)}")
    return raw


def _validate_keys(raw: Any) -> List[str]:
    """Explicit object keys: ``.json``, no ``..``, under the export root or the plan prefix."""
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list):
        raise _RequestError(400, "keys must be a list of object keys")
    if len(items) > _MAX_FLOWS_CEILING:
        raise _RequestError(400, f"at most {_MAX_FLOWS_CEILING} keys per request")
    roots = _allowed_roots()
    keys: List[str] = []
    for key in items:
        if (
            not isinstance(key, str)
            or not key.endswith(".json")
            or ".." in key
            or not key.startswith(roots)
            or len(key) > _MAX_KEY_LENGTH
        ):
            raise _RequestError(
                400, f"key not allowed: {str(key)[:200]!r} (must end .json and start with {' or '.join(roots)})"
            )
        if key not in keys:
            keys.append(key)
    return keys


def _validate_names(raw: Any) -> List[str]:
    """``flow_names``: resource display names."""
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(n, str) and n.strip() for n in items):
        raise _RequestError(400, "flow_names must be a list of resource names")
    if len(items) > _MAX_FLOWS_CEILING:
        raise _RequestError(400, f"at most {_MAX_FLOWS_CEILING} flow_names per request")
    return list(dict.fromkeys(items))


def _parse_request(payload: Dict[str, Any], trigger: str) -> _ImportRequest:
    """Validate the fields batch and API requests share, plus the API-only selection fields."""
    request = _ImportRequest(
        source_env=_validate_source_env(payload.get("source_env")),
        bucket=_resolve_bucket(payload.get("bucket")),
        mode=_validate_mode(payload.get("mode")),
        change_id=_validate_change_id(payload.get("change_id")),
        flow_prefix=_validate_prefix(payload["flow_prefix"]) if payload.get("flow_prefix") else None,
    )
    if trigger != "api":
        return request
    has_names = payload.get("flow_names") not in (None, "", [])
    has_keys = payload.get("keys") not in (None, "", [])
    if has_names and has_keys:
        raise _RequestError(400, "keys and flow_names cannot be combined")
    if not has_names and not has_keys:
        raise _RequestError(400, "flow_names or keys is required for a manual import")
    request.flow_names = _validate_names(payload["flow_names"]) if has_names else []
    request.keys = _validate_keys(payload["keys"]) if has_keys else None
    request.rollback = _validate_bool(
        payload.get("rollback_on_failure"), "rollback_on_failure", _flag("ROLLBACK_ON_FAILURE", True)
    )
    return request


# ==========================================================================
# Multi-pass batch loop
# ==========================================================================
def _prepare_pass_context(
    bucket: str, keys: List[str], source_env: str, max_passes: int, trigger: str = "batch"
) -> _PassContext:
    """Load every key once, apply the unpublished guard, order documents topologically.

    Documents are read a single time (pass 1); later passes reuse them, so
    a 5-pass run costs one S3 read per key. A key that no longer exists is
    ``skipped`` (``no export found``); one that cannot be read or violates
    the contract is a terminal failure.
    """
    ctx = _PassContext(bucket=bucket, source_env=source_env, pass_num=0, max_passes=max(1, max_passes), trigger=trigger)
    documents: List[Dict[str, Any]] = []
    by_doc_key: Dict[str, str] = {}
    import_unpublished = _flag("IMPORT_UNPUBLISHED", False)
    for key in keys:
        if _is_ignorable_key(key):
            continue
        # A document that can never import (invalid JSON, contract violation)
        # is a terminal failure on pass 1 - no later pass could change it.
        meta = _FlowMeta(key=key)
        try:
            raw = flow_importer._S3_CLIENT.get_flow(bucket, key)
            meta.document = flow_importer._normalise_document(raw, source=f"s3://{bucket}/{key}")
        except FlowNotFoundError as exc:
            logger.warning("Not found: %s: %s", key, exc)
            ctx.results.append({"resource_name": key, "status": "skipped", "reason": _NOT_FOUND_REASON, "key": key})
            continue
        except FlowValidationError as exc:
            meta.error = str(exc)
            logger.error("Cannot load %s: %s", key, exc)
        except Exception as exc:  # noqa: BLE001 - one unreadable key must not abort the batch
            meta.error = f"{type(exc).__name__}: {exc}"
            logger.error("Cannot read s3://%s/%s: %s", bucket, key, exc)
        if meta.document is not None and connect_template.is_unpublished(meta.document) and not import_unpublished:
            logger.warning("Skipped %s: unpublished in source (status SAVED); IMPORT_UNPUBLISHED is not true", key)
            ctx.results.append(flow_importer._result(meta.document, "skipped", reason=_UNPUBLISHED_REASON, key=key))
            continue
        ctx.meta[key] = meta
        if meta.document is not None:
            documents.append(meta.document)
            by_doc_key[_doc_id(meta.document)] = key
        else:
            ctx.failures.append({"key": key, "error": meta.error, "pass": 1, "terminal": True})
            ctx.results.append({"resource_name": key, "status": "failed", "error": meta.error, "key": key, "pass": 1})
    if flow_importer._RESOLVER is not None and flow_importer._RESOLVER.source_env != source_env:
        flow_importer._RESOLVER.source_env = source_env
    ordered, info = flow_importer._order_for_import(documents)
    ctx.info = info
    ctx.ordered = ordered
    ctx.doc_keys = by_doc_key
    ctx.pending = [by_doc_key[_doc_id(d)] for d in ordered]
    logger.info("Batch of %s key(s): %s importable, %s unreadable", len(keys), len(ctx.pending), len(ctx.failures))
    return ctx


def _create_stubs_for_pass(ctx: _PassContext) -> None:
    """Phase 1: create a stub for every pending resource that does not exist yet.

    Guarded by ``ctx.pass_num == 1`` - re-stubbing on a later pass would
    overwrite real content imported by an earlier pass.
    """
    if ctx.pass_num != 1:
        return
    for key in ctx.pending:
        meta = ctx.meta[key]
        try:
            meta.stub = flow_importer._ensure_stub(meta.document, ctx.pass_num)
        except Exception as exc:  # noqa: BLE001 - a failed stub is retried as a normal import
            logger.warning("Stub failed (pass %d): %s: %s", ctx.pass_num, key, flow_importer._error_text(exc))
            meta.stub = {"status": "failed", "error": flow_importer._error_text(exc)}
    created = [k for k in ctx.pending if (ctx.meta[k].stub or {}).get("status") == "stub_created"]
    logger.info("Phase 1 (pass %d): %s stub(s) created", ctx.pass_num, len(created))


def _process_key_in_pass(key: str, ctx: _PassContext) -> None:
    """Import one pending key in the current pass; failures go to ``_record_key_failure``."""
    meta = ctx.meta[key]
    meta.attempts += 1
    try:
        result = flow_importer._import_document(meta.document, ctx.pass_num, ctx.max_passes)
    except Exception as exc:  # noqa: BLE001 - classified in _record_key_failure
        _record_key_failure(key, exc, ctx)
        return
    result.update({"key": key, "stub": (meta.stub or {}).get("status"), "attempts": meta.attempts})
    if result.get("status") == "updated" and result.get("created_this_run"):
        # Phase 1 created a stub and phase 2 filled it: the resource did not exist before this run,
        # which is what the plan called "create" and what an operator needs to see.
        result["status"] = "created"
    ctx.results.append(result)
    ctx.imported.add(key)
    ctx.deferred.pop(key, None)
    ctx.imported_this_pass += 1
    logger.info("Imported (pass %d): %s", ctx.pass_num, key)


def _record_key_failure(key: str, e: BaseException, ctx: _PassContext) -> None:
    """Record a failed key: retried next pass, terminal only on the final pass.

    A failure on pass 1 of 5 is EXPECTED when a dependency has not been
    imported yet; reporting it would be noise. Content that Connect rejects
    for reasons no other import can change is still retried - its error
    message is kept so the final-pass failure explains itself.
    """
    meta = ctx.meta[key]
    text = flow_importer._error_text(e)
    terminal = ctx.pass_num == ctx.max_passes
    if terminal:
        dependants: List[str] = []
        graph = ctx.info.get("graph")
        if graph and meta.document is not None:
            dependants = _dependants_of(graph, f"{meta.document['resource_type']}:{meta.document['resource_name']}")
        logger.error(
            "Failed (pass %d of %d, terminal): %s: %s%s",
            ctx.pass_num,
            ctx.max_passes,
            key,
            text,
            f" - {len(dependants)} resource(s) depend on it: {dependants[:10]}" if dependants else "",
        )
        ctx.failures.append({"key": key, "error": text, "pass": ctx.pass_num, "terminal": True})
        result = flow_importer._result(meta.document or {}, "failed", error=text, key=key, pass_num=ctx.pass_num)
        result.update({"stub": (meta.stub or {}).get("status"), "attempts": meta.attempts})
        unresolved = getattr(e, "unresolved", None)
        if unresolved:
            result["unresolved"] = unresolved
        ctx.results.append(result)
    else:
        logger.warning("Deferred (pass %d of %d): %s: %s", ctx.pass_num, ctx.max_passes, key, text)
        ctx.deferred[key] = text


def _record_no_progress(ctx: _PassContext) -> None:
    """Stop early: a pass imported nothing, so further passes cannot help.

    Every still-pending key is recorded as a terminal failure with the last
    error seen for it, and ``stopped_early`` is set for the summary.
    """
    ctx.stopped_early = True
    pending = [k for k in ctx.pending if k not in ctx.imported]
    logger.warning(
        "No progress in pass %d of %d; stopping early with %s pending key(s): %s",
        ctx.pass_num,
        ctx.max_passes,
        len(pending),
        pending[:20],
    )
    for key in pending:
        meta = ctx.meta[key]
        text = ctx.deferred.get(key, "no progress")
        ctx.failures.append({"key": key, "error": text, "pass": ctx.pass_num, "terminal": True})
        result = flow_importer._result(meta.document or {}, "failed", error=text, key=key, pass_num=ctx.pass_num)
        result.update({"stub": (meta.stub or {}).get("status"), "attempts": meta.attempts, "no_progress": True})
        ctx.results.append(result)
    ctx.pending = []


def _run_passes(ctx: _PassContext) -> None:
    """Phase 1 stubs, then up to ``max_passes`` sweeps over the pending keys.

    The time budget is checked before the stub phase too: stubs created
    without time left to import their content are left behind as stubs.
    """
    while ctx.pending and ctx.pass_num < ctx.max_passes:
        ctx.pass_num += 1
        ctx.imported_this_pass = 0
        if _out_of_time(ctx):
            break
        _create_stubs_for_pass(ctx)
        logger.info("Pass %d of %d: %s key(s) pending", ctx.pass_num, ctx.max_passes, len(ctx.pending))
        for key in list(ctx.pending):
            if _out_of_time(ctx):
                break
            _process_key_in_pass(key, ctx)
        ctx.pending = [k for k in ctx.pending if k not in ctx.imported]
        if ctx.pending and ctx.imported_this_pass == 0 and ctx.pass_num < ctx.max_passes:
            _record_no_progress(ctx)
            break


def _run_key_passes(
    bucket: str,
    keys: List[str],
    source_env: str,
    max_passes: int = _DEFAULT_MAX_PASSES,
    trigger: str = "batch",
    change_id: Optional[str] = None,
    mode: str = "apply",
    rollback: bool = False,
    preflight: bool = False,
    skipped: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Plan or multi-pass import of ``keys``; returns the response body.

    Pass 1 creates stubs and imports what it can; each later pass re-imports
    only the keys still pending, now that more targets exist. The loop ends
    when nothing is pending, the pass budget is spent, or a pass makes no
    progress.

    Args:
        bucket: export bucket.
        keys: object keys to import.
        source_env: source environment name.
        max_passes: pass budget.
        trigger: ``batch`` | ``s3`` | ``s3_fallback`` | ``api`` (recorded in the body).
        change_id: change reference passed to ``flow_importer.begin_run``.
        mode: ``apply`` or ``plan`` (read-only).
        rollback: journal overwrites and restore them when the run fails or runs out of time.
        preflight: plan the whole set first and change nothing when a reference is unresolved.
        skipped: result rows for requested resources that were never found (part of the body and counts).
    """
    ctx = _prepare_pass_context(bucket, keys, source_env, max_passes, trigger)
    ctx.change_id = change_id
    ctx.mode = mode
    ctx.results.extend(skipped or [])
    if mode == "plan":
        return _finalise_plan(ctx)
    ctx.journal = bool(rollback)
    flow_importer.begin_run(change_id, journal=ctx.journal)
    if not preflight or _preflight_passed(ctx):
        _run_passes(ctx)
        if ctx.journal and (_summarise(ctx.results)["failed"] or ctx.time_budget_exhausted):
            _rollback(ctx)
    return _finalise_passes(ctx)


def _run_prefix_passes(bucket: str, prefix: str, source_env: str, max_passes: int = 5) -> Dict[str, Any]:
    """Multi-pass import of the newest export of every resource under ``prefix``."""
    keys = [k for k in flow_importer._S3_CLIENT.list_flows(bucket, prefix) if not _is_ignorable_key(k)]
    logger.info("Prefix s3://%s/%s: %s key(s)", bucket, prefix, len(keys))
    return _run_key_passes(bucket, keys, source_env, max_passes, trigger="batch")


# ==========================================================================
# Plan, preflight, rollback, release
# ==========================================================================
def _plan_rows(ctx: _PassContext) -> List[Dict[str, Any]]:
    """``flow_importer.plan_documents`` over the ordered set, each row tagged with its key."""
    rows: List[Dict[str, Any]] = []
    for row in flow_importer.plan_documents(ctx.ordered) if ctx.ordered else []:
        row = dict(row)
        row.setdefault("unresolved", [])
        row["key"] = ctx.doc_keys.get(_doc_id(row))
        rows.append(row)
    return rows


def _finalise_plan(ctx: _PassContext) -> Dict[str, Any]:
    """Body of a plan run: one row per resource, ``failed`` when a reference is unresolved."""
    try:
        rows = _plan_rows(ctx)
    except Exception as exc:  # noqa: BLE001 - reported per resource; a plan never writes
        text = flow_importer._error_text(exc)
        logger.error("Plan could not be computed: %s", text)
        rows = [
            flow_importer._result(ctx.meta[key].document, "failed", error=f"plan failed: {text}", key=key)
            for key in ctx.pending
        ]
    for row in rows:
        if row.get("status") == "failed":
            continue
        if row["unresolved"]:
            row["status"] = "failed"
            row["error"] = f"unresolved reference(s) {_ref_summary(row['unresolved'])}"
        else:
            row["status"] = "planned"
    ctx.results.extend(rows)
    actions = [r.get("action") for r in rows]
    plan = {
        "create": actions.count("create"),
        "update": actions.count("update"),
        "unchanged": actions.count("unchanged"),
        "unresolved": sum(1 for r in rows if r.get("unresolved")),
    }
    body: Dict[str, Any] = dict(_summarise(ctx.results))
    body.update(
        {
            "results": ctx.results,
            "mode": "plan",
            "plan": plan,
            "order": ctx.info.get("order", []),
            "cycles": ctx.info.get("cycles", []),
            "trigger": ctx.trigger,
            "change_id": ctx.change_id,
        }
    )
    logger.info("Plan: %s", plan)
    return body


def _fail_all_pending(ctx: _PassContext, error_for: Any) -> None:
    """Record every pending resource as failed (``error_for(document) -> (error, refs)``) and stop."""
    for key in ctx.pending:
        document = ctx.meta[key].document
        error, refs = error_for(document)
        result = flow_importer._result(document, "failed", error=error, key=key)
        if refs:
            result["unresolved"] = refs
        ctx.results.append(result)
    ctx.pending = []


def _preflight_passed(ctx: _PassContext) -> bool:
    """Plan the whole set before any stub; False (and every resource failed) when it must not proceed.

    Unresolved references stop the run unless ``FORCE_IMPORT_WITH_DUMMIES=true``
    (then they are reported and the import continues, exactly as the passes
    would). A planner that raises stops the run too - "nothing was changed"
    is the promise a preflight makes - except ``NotImplementedError``: a
    build without a planner behaves like ``PREFLIGHT=false``.
    """
    try:
        rows = _plan_rows(ctx)
    except NotImplementedError as exc:
        ctx.preflight_error = flow_importer._error_text(exc)
        logger.warning("Preflight unavailable in this build (%s); importing without it", ctx.preflight_error)
        return True
    except Exception as exc:  # noqa: BLE001 - any planner failure stops the run before a write
        text = flow_importer._error_text(exc)
        ctx.preflight_error = text
        ctx.preflight = {"passed": False, "unresolved": [], "error": text}
        logger.error("Preflight could not run, nothing is changed: %s", text)
        _fail_all_pending(ctx, lambda _doc: (f"preflight: could not run ({text}); nothing was changed", None))
        return False
    unresolved: List[Dict[str, Any]] = []
    own: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        for ref in row["unresolved"]:
            entry = dict(ref, resource_type=row.get("resource_type"), resource_name=row.get("resource_name"))
            unresolved.append(entry)
            own.setdefault(_doc_id(row), []).append(ref)
    passed = not unresolved or _flag("FORCE_IMPORT_WITH_DUMMIES", False)
    ctx.preflight = {"passed": passed, "unresolved": unresolved}
    if passed:
        if unresolved:
            logger.warning(
                "Preflight: %s unresolved reference(s); FORCE_IMPORT_WITH_DUMMIES=true, importing with dummies: %s",
                len(unresolved),
                _ref_summary(unresolved, with_names=True),
            )
        return True
    everything = _ref_summary(unresolved, with_names=True)
    logger.error("Preflight failed, nothing is changed: unresolved reference(s) %s", everything)

    def error_for(document: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
        # A resource without its own gaps is listed with every gap of the set: those stop it too.
        refs = own.get(_doc_id(document), [])
        listed = _ref_summary(refs) if refs else everything
        return f"preflight: unresolved reference(s) {listed}; nothing was changed", refs

    _fail_all_pending(ctx, error_for)
    return False


def _created_by_run(result: Dict[str, Any]) -> bool:
    """Created as a resource, or as a phase-1 stub that the content import then overwrote."""
    return result.get("status") == "created" or result.get("stub") == "stub_created"


def _rollback(ctx: _PassContext) -> None:
    """Restore every journaled overwrite and rewrite the result rows to match.

    Restored resources become ``rolled_back``; resources this run created
    stay ``created`` / ``updated`` with a note (nothing references them after
    the restore, and deleting them could break a flow someone else pointed at
    them meanwhile); a failed restore is recorded on the row.
    """
    ctx.rollback_ran = True
    try:
        ctx.rollback_results = list(flow_importer.rollback_changes() or [])
    except Exception as exc:  # noqa: BLE001 - keep the per-resource results when the rollback itself breaks
        ctx.rollback_error = flow_importer._error_text(exc)
        logger.exception("Rollback failed: %s", ctx.rollback_error)
    # Rows are matched by resource ID when the rollback row has one: two flows
    # of different ContactFlowTypes can share a name.
    by_id: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
    for row in ctx.rollback_results:
        if row.get("id"):
            by_id[str(row["id"])] = row
        else:
            by_name[(row.get("resource_type"), row.get("resource_name"))] = row
    for result in ctx.results:
        if result.get("status") not in _IMPORTED_STATUSES:
            continue
        ident = (result.get("resource_type"), result.get("resource_name"))
        row = by_id.get(str(result.get("id"))) or by_name.get(ident)
        if row is not None and row.get("status") == "restored":
            result["rolled_back_from"] = result["status"]
            result["status"] = "rolled_back"
        elif row is not None:
            result["rollback_error"] = str(row.get("error") or row.get("status"))
        elif _created_by_run(result):
            result["note"] = _KEPT_NOTE
    restored = sum(1 for row in ctx.rollback_results if row.get("status") == "restored")
    logger.warning(
        "Rollback (change %s): %s restored, %s restore failure(s)",
        ctx.change_id or "-",
        restored,
        len(ctx.rollback_results) - restored,
    )


def _publish_release(ctx: _PassContext, counts: Dict[str, int]) -> Optional[List[Dict[str, Any]]]:
    """Move ``RELEASE_ALIAS_NAME`` to new versions after a fully successful apply; None when not run.

    Only a run that would answer 200 releases: an alias that points at half
    a promotion is worse than an alias that did not move.
    """
    alias = os.environ.get("RELEASE_ALIAS_NAME", "").strip()
    if not alias:
        return None
    if counts["failed"] or counts["skipped"] or counts["rolled_back"] or ctx.rollback_ran:
        logger.warning("Release alias %s not moved: the run did not fully succeed", alias)
        return None
    if not any(r.get("status") in _SUCCESS_STATUSES for r in ctx.results):
        return None
    try:
        rows = list(flow_importer.publish_release(alias, ctx.results) or [])
    except Exception as exc:  # noqa: BLE001 - a broken release must answer 207, not lose the import results
        logger.exception("Release %s failed", alias)
        rows = [{"resource_type": None, "resource_name": None, "status": "release_failed", "error": str(exc)}]
    failed = [r for r in rows if r.get("status") == "release_failed"]
    if failed:
        logger.error("Release alias %s failed for %s resource(s): %s", alias, len(failed), failed[:5])
    else:
        logger.info("Release alias %s moved for %s resource(s)", alias, len(rows))
    return rows


def _archive_enabled() -> bool:
    """``ARCHIVE_AFTER_IMPORT`` (default false).

    Off by default so an importer reading a bucket it does not own never
    mutates it; the destination stack turns it on for its own import bucket.
    """
    return _flag("ARCHIVE_AFTER_IMPORT", False)


def _archive_after_success(ctx: _PassContext) -> int:
    """Archive imported keys and their older versions; returns the number of imported keys moved.

    Only successfully imported keys are archived (a failed key stays in
    place so the next scheduled batch retries it), never after a rollback
    (the target holds the previous content again), never in plan mode and
    never under ``PLAN_PREFIX``.
    """
    if ctx.mode != "apply" or ctx.rollback_ran or not _archive_enabled():
        return 0
    keys = [k for k in sorted(ctx.imported) if not _is_plan_key(k)]
    if not keys:
        return 0
    outcome = flow_importer._S3_CLIENT.archive_imported(ctx.bucket, keys, os.environ.get("ARCHIVE_ROOT", "archive"))
    ctx.superseded_archived = int(outcome.get("superseded", 0))
    return int(outcome.get("archived", 0))


def _finalise_passes(ctx: _PassContext) -> Dict[str, Any]:
    """Release, archive, report leftover stubs and the dummy roll-up, and build the body."""
    counts = _summarise(ctx.results)
    ctx.release = _publish_release(ctx, counts)
    archived = _archive_after_success(ctx)
    imported_nodes = [_doc_id(ctx.meta[k].document) for k in ctx.imported]
    leftovers = flow_importer._RESOLVER._stub_summary(imported_nodes) if flow_importer._RESOLVER else []
    body: Dict[str, Any] = dict(counts)
    body.update(
        {
            "results": ctx.results,
            "mode": "apply",
            "passes": ctx.pass_num,
            "max_passes": ctx.max_passes,
            "stopped_early": ctx.stopped_early,
            "time_budget_exhausted": ctx.time_budget_exhausted,
            "pending": ctx.pending_rows,
            "archived": archived,
            "archived_superseded": ctx.superseded_archived,
            "leftover_stubs": leftovers,
            "order": ctx.info.get("order", []),
            "cycles": ctx.info.get("cycles", []),
            "rollback": ctx.rollback_ran,
            "rollback_results": ctx.rollback_results,
            "preflight": ctx.preflight,
            "release": ctx.release,
            "listing_truncated": False,
            "trigger": ctx.trigger,
            "change_id": ctx.change_id,
        }
    )
    if ctx.preflight_error:
        body["preflight_error"] = ctx.preflight_error
    if ctx.rollback_error:
        body["rollback_error"] = ctx.rollback_error
    if flow_importer._RESOLVER is not None:
        body["resolution"] = flow_importer._RESOLVER.resolution_summary()
    logger.info(
        "Import finished after %d of %d pass(es): %s imported, %s unchanged, %s failed, %s skipped, "
        "%s rolled back%s",
        ctx.pass_num,
        ctx.max_passes,
        counts["imported"],
        counts["unchanged"],
        counts["failed"],
        counts["skipped"],
        counts["rolled_back"],
        " (stopped early)" if ctx.stopped_early else "",
    )
    return body


# ==========================================================================
# Metrics and completion
# ==========================================================================
def _count_unresolved(results: List[Dict[str, Any]]) -> int:
    """Unresolved references behind failed rows plus dummies imported with ``FORCE_IMPORT_WITH_DUMMIES``."""
    total = 0
    for result in results:
        if result.get("status") == "failed":
            total += len(result.get("unresolved") or [])
        elif result.get("status") in _SUCCESS_STATUSES:
            total += len((result.get("report") or {}).get("dummies") or [])
    return total


def _emit_metrics(body: Dict[str, Any]) -> None:
    """One EMF record per apply invocation (the stacks alarm on these)."""
    emf_metrics.emit(
        {
            "ResourcesImported": body.get("imported", 0),
            "ResourcesUnchanged": body.get("unchanged", 0),
            "ResourcesFailed": body.get("failed", 0),
            "ResourcesRolledBack": body.get("rolled_back", 0),
            "LeftoverStubs": len(body.get("leftover_stubs") or []),
            "UnresolvedReferences": _count_unresolved(body.get("results") or []),
        }
    )


def _finish(body: Dict[str, Any], notify_trigger: str, status: Optional[int] = None) -> Dict[str, Any]:
    """Metrics (apply only), notification (the notifier ignores plans) and the response."""
    if body.get("mode", "apply") == "apply":
        _emit_metrics(body)
    _notify_batch_results(body, notify_trigger)
    return _response(status or _status_code(body), body)


def _listing_truncated(s3: Any) -> bool:
    """Whether the S3 wrapper's latest listing hit ``LIST_MAX_OBJECTS`` (False for wrappers without the flag)."""
    return bool(getattr(s3, "listing_truncated", False))


def _list_keys(bucket: str, prefixes: List[str]) -> Tuple[List[str], bool]:
    """Newest export key per resource under each prefix, and whether any listing hit ``LIST_MAX_OBJECTS``."""
    s3 = flow_importer._S3_CLIENT
    keys: List[str] = []
    truncated = False
    for prefix in prefixes:
        keys.extend(k for k in s3.list_flows(bucket, prefix) if not _is_ignorable_key(k))
        truncated = truncated or _listing_truncated(s3)
    return keys, truncated


def _merge_bodies(bodies: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One body for an S3 event with several records (each record is its own run)."""
    merged: Dict[str, Any] = {"results": [r for b in bodies for r in b.get("results") or []]}
    for key in ("pending", "leftover_stubs", "order", "cycles", "rollback_results"):
        merged[key] = [item for b in bodies for item in b.get(key) or []]
    for key in ("archived", "archived_superseded"):
        merged[key] = sum(int(b.get(key) or 0) for b in bodies)
    for key in ("stopped_early", "time_budget_exhausted", "listing_truncated", "rollback"):
        merged[key] = any(b.get(key) for b in bodies)
    releases = [b["release"] for b in bodies if b.get("release") is not None]
    merged.update(
        {
            "passes": max(int(b.get("passes") or 0) for b in bodies),
            "max_passes": max(int(b.get("max_passes") or 0) for b in bodies),
            "preflight": None,
            "release": [row for rows in releases for row in rows] if releases else None,
            "resolution": bodies[-1].get("resolution"),
            "mode": "apply",
            "trigger": "s3",
            "change_id": None,
        }
    )
    return merged


# ==========================================================================
# Trigger handlers
# ==========================================================================
def _fallback_to_batch(bucket: str, key: str, source_env: str) -> Dict[str, Any]:
    """Re-run a failed single-file import as a multi-pass batch over the source environment.

    A single object can only import when everything it references already
    exists in the target. When it references a flow / module / view that is
    exported but not yet imported, importing the whole source environment
    (dependency-ordered, with stubs) is what resolves it. The triggering key
    is always included, even if it sits outside the default prefixes.
    """
    prefixes = _default_prefixes(source_env)
    own_prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
    if own_prefix and not any(own_prefix.startswith(p) for p in prefixes):
        prefixes.append(own_prefix)
    keys, truncated = _list_keys(bucket, prefixes)
    keys = sorted(set(keys) | {key})
    if len(keys) > _DEFAULT_MAX_FLOWS:
        logger.warning("Fallback batch has %s key(s); importing the first %s", len(keys), _DEFAULT_MAX_FLOWS)
        keys = sorted(set(keys[: _DEFAULT_MAX_FLOWS - 1]) | {key})
    logger.warning("Falling back to a batch import of %s key(s) to resolve %s", len(keys), key)
    body = _run_key_passes(bucket, keys, source_env, _DEFAULT_MAX_PASSES, trigger="s3_fallback")
    body["fallback_from"] = key
    body["listing_truncated"] = truncated
    return body


def _handle_unresolved(bucket: str, key: str, source_env: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Decide what to do with a single-file import that failed on unresolved references.

    Flow / module / view gaps (including zero-UUID flow dummies) can be
    closed by importing the rest of the export -> ``_fallback_to_batch``.
    Queue, prompt, Lambda... gaps need the resource (or a mapping) in the
    target; the body is returned with ``unresolved_types`` so the
    notification says exactly what to create.
    """
    unresolved = [u for r in body.get("results", []) if r.get("status") == "failed" for u in r.get("unresolved") or []]
    if not unresolved:
        return body
    types = _extract_unresolved_types(unresolved)
    if set(types) & set(_BATCH_RESOLVABLE_TYPES) or _has_dummy_zero_flow_arns(unresolved):
        return _fallback_to_batch(bucket, key, source_env)
    body["unresolved_types"] = types
    logger.warning("%s needs target resources that do not exist: %s", key, types)
    return body


def _superseding_key(bucket: str, key: str) -> Optional[str]:
    """A newer save of the event's resource, if one exists (S3 events are not delivered in order)."""
    try:
        return flow_importer._S3_CLIENT.newer_version(bucket, key)
    except Exception as exc:  # noqa: BLE001 - the check is a guard; without it the event key imports as before
        logger.warning("Could not check for newer versions of %s: %s", key, exc)
        return None


def _do_single_file_import(bucket: str, key: str) -> Dict[str, Any]:
    """Import one S3 object (single pass); unresolved references go to ``_handle_unresolved``.

    One pass is enough for a self-contained object: its dependencies either
    exist in the target already or the object cannot import on its own. An
    event for an older save than one already in the bucket is skipped -
    importing it would roll the target back to older content.
    """
    source_env = os.environ.get("SOURCE_ENV", "dev01")
    newer = _superseding_key(bucket, key)
    if newer:
        logger.warning("Skipped %s: a newer export of the same resource exists (%s)", key, newer)
        row = {"resource_name": key, "status": "skipped", "reason": f"superseded by newer export {newer}", "key": key}
        return _run_key_passes(bucket, [], source_env, 1, trigger="s3", skipped=[row])
    body = _run_key_passes(bucket, [key], source_env, 1, trigger="s3")
    if body.get("failed"):
        body = _handle_unresolved(bucket, key, source_env, body)
    return body


def _handle_s3_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Import exactly the object(s) in an S3 ObjectCreated event.

    Keys arrive URL-encoded (``+`` for spaces). Each object is imported with
    ``_do_single_file_import``; results of several records are merged.
    Records for another bucket than ``S3_BUCKET`` (when set) and plan
    deliveries are ignored: a hand-made event must not widen what the
    importer reads.
    """
    configured = _default_bucket()
    targets: List[Tuple[str, str]] = []
    for record in event.get("Records") or []:
        s3 = record.get("s3") or {}
        bucket = (s3.get("bucket") or {}).get("name")
        key = unquote_plus((s3.get("object") or {}).get("key") or "")
        if not bucket or not key or _is_ignorable_key(key):
            continue
        if configured and bucket != configured:
            logger.warning("Ignored S3 event for s3://%s/%s: not the configured bucket (S3_BUCKET)", bucket, key)
            continue
        if _is_plan_key(key):
            logger.info("Ignored S3 event for plan delivery %s (read by mode=plan only)", key)
            continue
        targets.append((bucket, key))
    if not targets:
        return _response(200, {"skipped": 1, "message": "no importable object in event", "trigger": "s3"})
    bodies = [_do_single_file_import(bucket, key) for bucket, key in targets]
    body = bodies[0] if len(bodies) == 1 else _merge_bodies(bodies)
    body.update(_summarise(body["results"]))
    return _finish(body, "s3")


def _handle_batch_import(event: Dict[str, Any]) -> Dict[str, Any]:
    """Scheduled batch: ``{"action":"batch_import","source_env","flow_prefix","max_flows","max_passes","mode"}``.

    Without ``flow_prefix`` the three exporter folders for ``source_env`` are
    imported together - one dependency graph across flows, modules and views.
    ``max_flows`` caps the batch (default 100, ceiling 500) to bound runtime.
    Batch runs never preflight or roll back.
    """
    try:
        request = _parse_request(event, "batch")
        max_flows = min(int(event.get("max_flows") or _DEFAULT_MAX_FLOWS), _MAX_FLOWS_CEILING)
    except _RequestError as exc:
        return _error_response(exc.status, str(exc), trigger="batch")
    except (TypeError, ValueError):
        return _error_response(400, "max_flows must be an integer", trigger="batch")
    try:
        max_passes = int(event.get("max_passes") or _DEFAULT_MAX_PASSES)
    except (TypeError, ValueError):
        return _error_response(400, "max_passes must be an integer", trigger="batch")
    prefixes = [request.flow_prefix] if request.flow_prefix else _default_prefixes(request.source_env)
    keys, truncated = _list_keys(request.bucket, prefixes)
    if len(keys) > max_flows:
        logger.warning("Batch has %s key(s); importing the first %s (max_flows)", len(keys), max_flows)
        keys = keys[:max_flows]
    if not keys:
        body = {
            "message": f"nothing to import under {prefixes}",
            "listing_truncated": truncated,
            "mode": request.mode,
            "trigger": "batch",
            "change_id": request.change_id,
        }
        return _response(200, body)
    body = _run_key_passes(
        request.bucket, keys, request.source_env, max_passes, change_id=request.change_id, mode=request.mode
    )
    body["listing_truncated"] = truncated
    return _finish(body, "batch_import")


def _parse_api_payload(event: Dict[str, Any]) -> Dict[str, Any]:
    """API Gateway proxy (``body`` as a JSON string) or a direct invoke payload -> dict.

    Raises ``FlowValidationError`` for a body that is not a JSON object so
    the handler can answer 400 instead of failing the invocation.
    """
    body = event.get("body") if "body" in event else event
    if isinstance(body, str):
        try:
            body = json.loads(body or "{}")
        except ValueError as exc:
            raise FlowValidationError(f"request body is not valid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise FlowValidationError("request body must be a JSON object")
    return body


def _locate_names(request: _ImportRequest) -> Tuple[List[str], List[Dict[str, Any]], bool]:
    """Newest export of each name across the prefixes: ``(keys, skipped rows, listing truncated)``."""
    s3 = flow_importer._S3_CLIENT
    prefixes = [request.flow_prefix] if request.flow_prefix else _default_prefixes(request.source_env)
    located: Dict[str, Optional[str]] = {}
    truncated = False
    for name in request.flow_names:
        located[name] = None
        for prefix in prefixes:
            key = s3.find_latest_flow_export(request.bucket, prefix, name)
            truncated = truncated or _listing_truncated(s3)
            if key:
                located[name] = key
                break
    skipped = [
        {"resource_name": name, "status": "skipped", "reason": _NOT_FOUND_REASON}
        for name, key in located.items()
        if key is None
    ]
    return sorted({key for key in located.values() if key}), skipped, truncated


def _handle_api_import(event: Dict[str, Any]) -> Dict[str, Any]:
    """Manual / pipeline import (request fields: see the module docstring and the importer contract).

    ``flow_names`` imports the newest export of each name (names not found
    are ``skipped``); ``keys`` imports exactly those objects. ``mode=plan``
    changes nothing. An apply preflights (``PREFLIGHT``) and, with
    ``rollback_on_failure`` (default ``ROLLBACK_ON_FAILURE``), restores every
    overwrite when the run fails. ``change_id`` is recorded in the results,
    logs, notification and version descriptions.
    """
    try:
        request = _parse_request(_parse_api_payload(event), "api")
    except FlowValidationError as exc:
        return _error_response(400, str(exc), trigger="api")
    except _RequestError as exc:
        return _error_response(exc.status, str(exc), trigger="api")
    truncated = False
    skipped: List[Dict[str, Any]] = []
    if request.keys is not None:
        keys = request.keys
    else:
        keys, skipped, truncated = _locate_names(request)
        if not keys:
            body: Dict[str, Any] = dict(_summarise(skipped))
            body.update(
                {
                    "results": skipped,
                    "mode": request.mode,
                    "change_id": request.change_id,
                    "trigger": "api",
                    "listing_truncated": truncated,
                }
            )
            return _finish(body, "api", status=404)
    apply = request.mode == "apply"
    body = _run_key_passes(
        request.bucket,
        keys,
        request.source_env,
        _DEFAULT_MAX_PASSES,
        trigger="api",
        change_id=request.change_id,
        mode=request.mode,
        rollback=apply and request.rollback,
        preflight=apply and _flag("PREFLIGHT", True),
        skipped=skipped,
    )
    body["listing_truncated"] = truncated
    found = any(not (r.get("status") == "skipped" and r.get("reason") == _NOT_FOUND_REASON) for r in body["results"])
    return _finish(body, "api", status=None if found else 404)
