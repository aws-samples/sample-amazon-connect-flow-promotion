# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Event Handlers for Contact Flow Importer

One handler per trigger plus the multi-pass batch loop:

* **S3 ObjectCreated** (``Records[0].s3``) - import exactly the object(s) in
  the event.
* **EventBridge schedule** (``action == "batch_import"``) - import every
  resource under a prefix.
* **API Gateway / manual** (``flow_names``, or fallback) - import the named
  resources (newest export of each).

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

Response: ``{"statusCode": 200|207|4xx|500, "body": {imported, failed, skipped, results}}``;
207 = partial success.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set
from urllib.parse import unquote_plus

import flow_importer
from dependency_graph import _dependants_of
from sns_notifier import _notify_batch_results
from utils.errors import FlowNotFoundError, FlowValidationError

logger = logging.getLogger(__name__)

_FOLDERS = ("contact-flow-modules", "views", "contact-flows")
_EXPORT_ROOT = "connect-exports"
_DEFAULT_MAX_PASSES = 5
_DEFAULT_MAX_FLOWS = 100
_MAX_FLOWS_CEILING = 500
_TRUTHY = ("true", "1", "yes", "on")
_SUCCESS_STATUSES = ("created", "updated")
_PLACEHOLDER_RE = re.compile(r"\$\{[A-Za-z0-9_]+\}")
_ZERO_FLOW_ARN_FRAGMENT = "/contact-flow/00000000-0000-0000-0000-000000000000"
#: Unresolved types a wider (batch) import can satisfy.
_BATCH_RESOLVABLE_TYPES = ("contact_flow", "contact_flow_module", "view")
#: Stop starting new imports when less than this much Lambda time is left;
#: an import cut off mid-way leaves a stub, which is worse than not starting.
_SAFETY_MARGIN_SECONDS = 30.0
_DEADLINE: Optional[float] = None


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
    superseded_archived: int = 0


# ==========================================================================
# Helpers
# ==========================================================================
def _response(status: int, body: Dict[str, Any]) -> Dict[str, Any]:
    """Uniform Lambda response; the body always carries the four count/result keys."""
    for key, default in (("imported", 0), ("failed", 0), ("skipped", 0), ("results", [])):
        body.setdefault(key, default)
    return {"statusCode": status, "body": body}


def _summarise(results: List[Dict[str, Any]]) -> Dict[str, int]:
    """``{imported, failed, skipped}`` counts from per-resource results."""
    imported = sum(1 for r in results if r.get("status") in _SUCCESS_STATUSES)
    failed = sum(1 for r in results if r.get("status") == "failed")
    return {"imported": imported, "failed": failed, "skipped": len(results) - imported - failed}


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


def _is_ignorable_key(key: str) -> bool:
    """Manifests, archive copies and non-JSON objects are never imported."""
    archive_root = os.environ.get("ARCHIVE_ROOT", "archive").strip("/") or "archive"
    name = key.rsplit("/", 1)[-1].lower()
    return not key.endswith(".json") or name == "manifest.json" or key.startswith(f"{archive_root}/")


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


def _out_of_time(ctx: _PassContext) -> bool:
    """True when the remaining Lambda time is below the safety margin.

    Remaining keys are recorded as failed with an explicit reason (not
    archived), so the next scheduled batch picks them up again.
    """
    if _DEADLINE is None or _DEADLINE - time.monotonic() > _SAFETY_MARGIN_SECONDS:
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
        result = flow_importer._result(
            meta.document or {}, "failed", error="time budget exhausted", key=key, pass_num=ctx.pass_num
        )
        ctx.results.append(result)
        ctx.failures.append({"key": key, "error": "time budget exhausted", "pass": ctx.pass_num, "terminal": False})
    ctx.pending = []
    ctx.stopped_early = True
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
# Multi-pass batch loop
# ==========================================================================
def _prepare_pass_context(
    bucket: str, keys: List[str], source_env: str, max_passes: int, trigger: str = "batch"
) -> _PassContext:
    """Load every key once, order documents topologically and build the context.

    Documents are read a single time (pass 1); later passes reuse them, so
    a 5-pass run costs one S3 read per key.
    """
    ctx = _PassContext(bucket=bucket, source_env=source_env, pass_num=0, max_passes=max(1, max_passes), trigger=trigger)
    documents: List[Dict[str, Any]] = []
    by_doc_key: Dict[str, str] = {}
    for key in keys:
        if _is_ignorable_key(key):
            continue
        # A document that can never import (invalid JSON, contract violation)
        # is a terminal failure on pass 1 - no later pass could change it.
        meta = _FlowMeta(key=key)
        try:
            raw = flow_importer._S3_CLIENT.get_flow(bucket, key)
            meta.document = flow_importer._normalise_document(raw, source=f"s3://{bucket}/{key}")
        except (FlowValidationError, FlowNotFoundError) as exc:
            meta.error = str(exc)
            logger.error("Cannot load %s: %s", key, exc)
        except Exception as exc:  # noqa: BLE001 - one unreadable key must not abort the batch
            meta.error = f"{type(exc).__name__}: {exc}"
            logger.error("Cannot read s3://%s/%s: %s", bucket, key, exc)
        ctx.meta[key] = meta
        if meta.document is not None:
            documents.append(meta.document)
            by_doc_key[f"{meta.document['resource_type']}:{meta.document['resource_name']}"] = key
        else:
            ctx.failures.append({"key": key, "error": meta.error, "pass": 1, "terminal": True})
            ctx.results.append({"resource_name": key, "status": "failed", "error": meta.error, "key": key, "pass": 1})
    if flow_importer._RESOLVER is not None and flow_importer._RESOLVER.source_env != source_env:
        flow_importer._RESOLVER.source_env = source_env
    ordered, info = flow_importer._order_for_import(documents)
    ctx.info = info
    ctx.pending = [by_doc_key[f"{d['resource_type']}:{d['resource_name']}"] for d in ordered]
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


def _run_key_passes(
    bucket: str,
    keys: List[str],
    source_env: str,
    max_passes: int = _DEFAULT_MAX_PASSES,
    trigger: str = "batch",
    change_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Multi-pass import of ``keys``; returns the response body.

    Pass 1 creates stubs and imports what it can; each later pass re-imports
    only the keys still pending, now that more targets exist. The loop ends
    when nothing is pending, the pass budget is spent, or a pass makes no
    progress.
    """
    ctx = _prepare_pass_context(bucket, keys, source_env, max_passes, trigger)
    ctx.change_id = change_id
    while ctx.pending and ctx.pass_num < ctx.max_passes:
        ctx.pass_num += 1
        ctx.imported_this_pass = 0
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
    return _finalise_passes(ctx)


def _run_prefix_passes(bucket: str, prefix: str, source_env: str, max_passes: int = 5) -> Dict[str, Any]:
    """Multi-pass import of the newest export of every resource under ``prefix``."""
    keys = [k for k in flow_importer._S3_CLIENT.list_flows(bucket, prefix) if not _is_ignorable_key(k)]
    logger.info("Prefix s3://%s/%s: %s key(s)", bucket, prefix, len(keys))
    return _run_key_passes(bucket, keys, source_env, max_passes, trigger="batch")


def _archive_after_success(ctx: _PassContext) -> int:
    """Archive imported keys and their older versions (``ARCHIVE_AFTER_IMPORT``, default false).

    Only successfully imported keys are archived: a failed key stays in
    place so the next scheduled batch retries it automatically. Older
    versions of an imported resource go with it, so a later run can never
    pick an older save. Off by default so an importer reading a bucket it
    does not own never mutates it; the destination stack turns it on for
    its own import bucket. Returns the number of imported keys moved.
    """
    raw = os.environ.get("ARCHIVE_AFTER_IMPORT")
    if raw is None or raw.strip().lower() not in _TRUTHY:
        return 0
    if not ctx.imported:
        return 0
    archive_root = os.environ.get("ARCHIVE_ROOT", "archive")
    outcome = flow_importer._S3_CLIENT.archive_imported(ctx.bucket, sorted(ctx.imported), archive_root)
    ctx.superseded_archived = int(outcome.get("superseded", 0))
    return int(outcome.get("archived", 0))


def _finalise_passes(ctx: _PassContext) -> Dict[str, Any]:
    """Archive, report leftover stubs and the dummy roll-up, and build the body."""
    archived = _archive_after_success(ctx)
    imported_nodes = [
        f"{ctx.meta[k].document['resource_type']}:{ctx.meta[k].document['resource_name']}" for k in ctx.imported
    ]
    leftovers = flow_importer._RESOLVER._stub_summary(imported_nodes) if flow_importer._RESOLVER else []
    counts = _summarise(ctx.results)
    body: Dict[str, Any] = dict(counts)
    body.update(
        {
            "results": ctx.results,
            "passes": ctx.pass_num,
            "max_passes": ctx.max_passes,
            "stopped_early": ctx.stopped_early,
            "archived": archived,
            "archived_superseded": ctx.superseded_archived,
            "leftover_stubs": leftovers,
            "order": ctx.info.get("order", []),
            "cycles": ctx.info.get("cycles", []),
            "trigger": ctx.trigger,
            "change_id": ctx.change_id,
        }
    )
    if flow_importer._RESOLVER is not None:
        body["resolution"] = flow_importer._RESOLVER.resolution_summary()
    logger.info(
        "Import finished after %d of %d pass(es): %s imported, %s failed, %s skipped%s",
        ctx.pass_num,
        ctx.max_passes,
        counts["imported"],
        counts["failed"],
        counts["skipped"],
        " (stopped early - no progress)" if ctx.stopped_early else "",
    )
    return body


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
    keys: List[str] = []
    prefixes = _default_prefixes(source_env)
    own_prefix = key.rsplit("/", 1)[0] + "/" if "/" in key else ""
    if own_prefix and not any(own_prefix.startswith(p) for p in prefixes):
        prefixes.append(own_prefix)
    for prefix in prefixes:
        keys.extend(k for k in flow_importer._S3_CLIENT.list_flows(bucket, prefix) if not _is_ignorable_key(k))
    keys = sorted(set(keys) | {key})
    if len(keys) > _DEFAULT_MAX_FLOWS:
        logger.warning("Fallback batch has %s key(s); importing the first %s", len(keys), _DEFAULT_MAX_FLOWS)
        keys = sorted(set(keys[: _DEFAULT_MAX_FLOWS - 1]) | {key})
    logger.warning("Falling back to a batch import of %s key(s) to resolve %s", len(keys), key)
    body = _run_key_passes(bucket, keys, source_env, _DEFAULT_MAX_PASSES, trigger="s3_fallback")
    body["fallback_from"] = key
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


def _do_single_file_import(bucket: str, key: str) -> Dict[str, Any]:
    """Import one S3 object (single pass); unresolved references go to ``_handle_unresolved``.

    One pass is enough for a self-contained object: its dependencies either
    exist in the target already or the object cannot import on its own.
    """
    source_env = os.environ.get("SOURCE_ENV", "dev01")
    body = _run_key_passes(bucket, [key], source_env, 1, trigger="s3")
    if body.get("failed"):
        body = _handle_unresolved(bucket, key, source_env, body)
    return body


def _handle_s3_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Import exactly the object(s) in an S3 ObjectCreated event.

    Keys arrive URL-encoded (``+`` for spaces). Each object is imported with
    ``_do_single_file_import``; results of several records are merged.
    """
    targets: List[tuple] = []
    for record in event.get("Records") or []:
        s3 = record.get("s3") or {}
        bucket = (s3.get("bucket") or {}).get("name")
        key = unquote_plus((s3.get("object") or {}).get("key") or "")
        if bucket and key and not _is_ignorable_key(key):
            targets.append((bucket, key))
    if not targets:
        return _response(200, {"skipped": 1, "message": "no importable object in event"})
    bodies = [_do_single_file_import(bucket, key) for bucket, key in targets]
    body = bodies[0] if len(bodies) == 1 else {"results": [r for b in bodies for r in b["results"]]}
    body.update(_summarise(body["results"]))
    _notify_batch_results(body, "s3")
    return _response(200 if body["failed"] == 0 else 207, body)


def _handle_batch_import(event: Dict[str, Any]) -> Dict[str, Any]:
    """Scheduled batch: ``{"action":"batch_import","source_env","flow_prefix","max_flows"}``.

    Without ``flow_prefix`` the three exporter folders for ``source_env`` are
    imported together - one dependency graph across flows, modules and views.
    ``max_flows`` caps the batch (default 100, ceiling 500) to bound runtime.
    """
    source_env = event.get("source_env") or os.environ.get("SOURCE_ENV", "dev01")
    bucket = event.get("bucket") or _default_bucket()
    if not bucket:
        return _error_response(500, "S3_BUCKET is not set (and the event names no bucket)")
    try:
        max_flows = min(int(event.get("max_flows") or _DEFAULT_MAX_FLOWS), _MAX_FLOWS_CEILING)
    except (TypeError, ValueError):
        return _error_response(400, "max_flows must be an integer")
    prefixes = [event["flow_prefix"]] if event.get("flow_prefix") else _default_prefixes(source_env)
    keys: List[str] = []
    for prefix in prefixes:
        keys.extend(k for k in flow_importer._S3_CLIENT.list_flows(bucket, prefix) if not _is_ignorable_key(k))
    if len(keys) > max_flows:
        logger.warning("Batch has %s key(s); importing the first %s (max_flows)", len(keys), max_flows)
        keys = keys[:max_flows]
    if not keys:
        return _response(200, {"message": f"nothing to import under {prefixes}"})
    body = _run_key_passes(bucket, keys, source_env, int(event.get("max_passes") or _DEFAULT_MAX_PASSES))
    _notify_batch_results(body, "batch_import")
    return _response(200 if body["failed"] == 0 else 207, body)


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


def _handle_api_import(event: Dict[str, Any]) -> Dict[str, Any]:
    """Manual import: ``{"source_env","flow_names":[...],"change_id":"CHG..."}``.

    Names not found in the export bucket are reported per name (``skipped``
    with a reason) instead of failing the request; the found ones import in
    one multi-pass run. ``change_id`` is recorded in the result and the
    notification for change-control traceability.
    """
    try:
        payload = _parse_api_payload(event)
    except FlowValidationError as exc:
        return _error_response(400, str(exc))
    names = payload.get("flow_names") or []
    if isinstance(names, str):
        names = [names]
    if not names:
        return _error_response(400, "flow_names is required for a manual import")
    source_env = payload.get("source_env") or os.environ.get("SOURCE_ENV", "dev01")
    bucket = payload.get("bucket") or _default_bucket()
    if not bucket:
        return _error_response(500, "S3_BUCKET is not set (and the request names no bucket)")
    prefixes = [payload["flow_prefix"]] if payload.get("flow_prefix") else _default_prefixes(source_env)
    located: Dict[str, Optional[str]] = {}
    for name in (str(n) for n in names):
        # Newest export of each name, searched across the prefixes in order.
        located[name] = next(
            (k for k in (flow_importer._S3_CLIENT.find_latest_flow_export(bucket, p, name) for p in prefixes) if k),
            None,
        )
    missing = [name for name, key in located.items() if key is None]
    keys = sorted({key for key in located.values() if key})
    body: Dict[str, Any] = {"results": []}
    if keys:
        body = _run_key_passes(
            bucket, keys, source_env, _DEFAULT_MAX_PASSES, trigger="api", change_id=payload.get("change_id")
        )
    for name in missing:
        body["results"].append({"resource_name": name, "status": "skipped", "reason": "no export found"})
    body.update(_summarise(body["results"]))
    body["change_id"] = payload.get("change_id")
    _notify_batch_results(body, "api")
    status = 200 if body["failed"] == 0 and not missing else 207
    return _response(status if keys else 404, body)
