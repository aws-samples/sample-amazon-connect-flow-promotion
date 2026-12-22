# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
arn_substitution.py — ARN / UUID substitution engine for the Contact Flow Exporter
=======================================================================================

Turns environment-specific references inside Connect content into portable
``${<token>_<base64(key)>}`` placeholders that the importer resolves against
the target instance. The engine is registry-driven (``resource_types.py``) and
never hardcodes a resource type for ARN matching.

Passes, in order (the order matters):

1. Bare-UUID passes that need *action context* to know what a UUID refers to:
   ``InvokeFlowModule`` module IDs, ``UpdateContactEventHooks`` children and
   Data Table IDs (flow parameters and view templates). These run first because
   a bare UUID carries no type information - only its position does.
2. The registry pass over every string in the document, applying entries in
   registry order (most specific first).
3. ``ActionMetadata`` re-tokenisation: the console keeps a parallel metadata
   tree that repeats resource IDs for display. Every raw UUID tokenised above is
   replaced there too, otherwise the imported flow works but renders with
   broken/foreign names in the flow designer.

Strict mode (``STRICT_ARN_SUBSTITUTION=true``, default) raises
``UnresolvedResourceError`` when a Connect UUID cannot be mapped to a name -
exporting it raw would produce a template that silently points at a resource
in the *source* instance after import.

Responsibilities:
  - substitute_all_arns                      : run every pass, return (content, counts)
  - extract_substituted_variables            : list placeholders with decoded keys
  - template_references                      : decoded ``references`` block of a template (schema v2)
  - get_registry / resolvable_types          : registry introspection
  - substitute_<type>_arns                   : single-token registry passes (back-compat)
  - substitute_flow_module_ids               : bare module UUIDs in InvokeFlowModule
  - substitute_data_table_ids                : Data Table UUIDs in flow parameters
  - substitute_view_template_data_table_ids  : Data Table UUIDs in view Template
  - substitute_event_hook_references         : bare UUIDs under UpdateContactEventHooks
"""

import copy
import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from connect_template import build_references, decode_key, encode_key, make_placeholder
from resource_resolvers import UnresolvedResourceError
from resource_types import ARN_REGISTRY

logger = logging.getLogger(__name__)

__all__ = ["UnresolvedResourceError"]  # re-exported: callers historically import it from here

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_UUID_RE = re.compile(_UUID)
_BARE_UUID_RE = re.compile(r"^(" + _UUID + r")((?::[^\s\"]*)?)$")
_INSTANCE_IN_ARN_RE = re.compile(r"instance/(" + _UUID + r")")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z0-9_]+)\}")

#: Rendered values for the literal placeholders allowed in registry patterns.
_PATTERN_PLACEHOLDERS = {
    "{region}": r"[a-z]{2}(?:-[a-z]+)+-\d+",
    "{account}": r"\d{12}",
    # Generic UUID, NOT the running instance: flows reference other instances.
    "{instance_id}": r"(?:" + _UUID + r")",
}

_FLOW_MODULE_ACTION = "InvokeFlowModule"
_EVENT_HOOK_ACTION = "UpdateContactEventHooks"
_VIEW_EVENT_HOOK_KEYS = frozenset({"DefaultAgentUI", "DisconnectAgentUI"})
_DATA_TABLE_KEY_RE = re.compile(r"data_?table", re.IGNORECASE)
_COMPILED: Dict[str, "re.Pattern[str]"] = {}

#: Which bare-UUID passes ``_bare_uuid_passes`` runs.
_ALL_BARE_PASSES = frozenset({"modules", "hooks", "data_tables", "view_template"})


# ==========================================================================
# Private helpers (12)
# ==========================================================================
def _encode(value: str) -> str:
    """Base64-encode ``value`` with the Terraform/SSM-safe alphabet (``connect_template.encode_key``).

    The encoding is part of the exporter/importer/pipeline contract, so it is
    defined once in ``connect_template``; this wrapper keeps the engine's names.
    """
    return encode_key(value)


def _decode(encoded: str) -> Optional[str]:
    """Inverse of :func:`_encode` (``connect_template.decode_key``); returns None on malformed input."""
    return decode_key(encoded)


def _make_placeholder(token: str, key: str) -> str:
    """Build the ``${token_BASE64}`` placeholder for ``key`` (``connect_template.make_placeholder``)."""
    return make_placeholder(token, key)


def _build_pattern(token: str) -> "re.Pattern[str]":
    """Compiled regex for a registry token, rendered once per container.

    ``{region}``/``{account}``/``{instance_id}`` are expanded into generic
    regexes - ``{instance_id}`` deliberately matches ANY instance UUID.
    """
    if token not in _COMPILED:
        entry = next((e for e in ARN_REGISTRY if e["token"] == token), None)
        if entry is None:
            raise KeyError(f"Unknown token {token}")
        rendered = entry["pattern"]
        for literal, regex in _PATTERN_PLACEHOLDERS.items():
            rendered = rendered.replace(literal, regex)
        _COMPILED[token] = re.compile(rendered)
    return _COMPILED[token]


def _resolve_name(ctx: Dict[str, Any], token: str, raw_id: str, instance_id: Optional[str]) -> str:
    """Name for a Connect UUID; raise in strict mode, else fall back to the raw UUID.

    ``ctx["single"]`` is a resolver used for every instance; ``ctx["factory"]``
    builds the resolver for the instance the ARN actually points at, so
    cross-instance references resolve against the right instance.
    """
    iid = instance_id or ctx["instance_id"]
    resolver = ctx["single"]
    if resolver is None and ctx["factory"] is not None and iid:
        resolver = ctx["factory"](iid)
    name = resolver.resolve(token, raw_id) if resolver is not None else None
    if name:
        return name
    if ctx["strict"]:
        error = UnresolvedResourceError(
            f"Unresolvable {token} UUID {raw_id} (instance {iid or 'unknown'}). The resource may be "
            "deleted, in another account, or the Lambda role lacks the matching connect:List* "
            "permission. Set STRICT_ARN_SUBSTITUTION=false to export the raw UUID instead."
        )
        error.token, error.resource_id, error.instance_id = token, raw_id, iid
        raise error
    logger.warning("Unresolved %s UUID %s (instance %s) - encoding raw UUID (non-strict mode)", token, raw_id, iid)
    return raw_id


def _tokenise(ctx: Dict[str, Any], token: str, raw_id: Optional[str], name: str) -> str:
    """Build the placeholder, count it, and remember the raw UUID for the metadata pass."""
    placeholder = _make_placeholder(token, name)
    ctx["counts"][token] = ctx["counts"].get(token, 0) + 1
    if raw_id:
        ctx["raw_to_placeholder"][raw_id.lower()] = placeholder
    return placeholder


def _map_strings(obj: Any, func: Callable[[str], str]) -> Any:
    """Apply ``func`` to every string value (not dict keys) in a JSON tree."""
    if isinstance(obj, str):
        return func(obj)
    if isinstance(obj, list):
        return [_map_strings(item, func) for item in obj]
    if isinstance(obj, dict):
        return {key: _map_strings(value, func) for key, value in obj.items()}
    return obj


def _run(
    content: Any,
    resolvers: Any,
    instance_id: Optional[str],
    strict: Optional[bool],
    step: Callable[[Any, Dict[str, Any]], Any],
) -> Tuple[Any, Dict[str, Any]]:
    """Shared runner: parse, build the context, run ``step``, re-tokenise metadata, restore type.

    ``content`` may be a dict or a JSON string; the same type is returned and
    the input is never mutated. ``resolvers`` may be a resolver object
    (``.resolve(type, id)``) or a factory ``f(instance_id) -> resolver``;
    None means the cached per-instance factory from ``data_table_resolver``.
    """
    was_string = False
    if isinstance(content, str):
        try:
            data, was_string = json.loads(content), True
        except (TypeError, ValueError):
            data = content
    else:
        data = copy.deepcopy(content)
    if resolvers is None:
        from data_table_resolver import _get_resource_resolvers

        factory, single = _get_resource_resolvers, None
    elif callable(resolvers) and not hasattr(resolvers, "resolve"):
        factory, single = resolvers, None
    else:
        factory, single = None, resolvers
    if strict is None:
        strict = os.environ.get("STRICT_ARN_SUBSTITUTION", "true").strip().lower() not in ("false", "0", "no", "off")
    ctx: Dict[str, Any] = {
        "instance_id": instance_id,
        "strict": strict,
        "counts": {},
        "raw_to_placeholder": {},
        "factory": factory,
        "single": single,
    }
    data = step(data, ctx)
    _metadata_pass(data, ctx)
    return (json.dumps(data) if was_string else data), ctx


def _bare_uuid_passes(data: Any, ctx: Dict[str, Any], passes: frozenset = _ALL_BARE_PASSES) -> Any:
    """Tokenise bare UUIDs whose type is known only from their position.

    * ``modules`` - ``InvokeFlowModule.Parameters.FlowModuleId``; the qualifier
      (``:$LATEST``) is dropped because the importer re-appends what the
      target needs, and a single convention avoids doubling it.
    * ``hooks`` - ``UpdateContactEventHooks`` children, typed view vs flow by
      the shared rules (``useSetEventHook``, ``DefaultAgentUI``/``DisconnectAgentUI``).
      ARN-valued hooks are left to the registry pass.
    * ``data_tables`` - Data Table UUIDs in action parameters: any known
      table UUID, or an unknown UUID under a data-table-named key.
    * ``view_template`` - known Data Table UUIDs anywhere in a view ``Template``
      (free-form, so only *known* tables may be touched).
    """
    if not isinstance(data, dict):
        return data
    actions = (
        [a for a in data.get("Actions") or [] if isinstance(a, dict)] if isinstance(data.get("Actions"), list) else []
    )
    metadata = data.get("Metadata") if isinstance(data.get("Metadata"), dict) else {}
    action_meta = metadata.get("ActionMetadata") if isinstance(metadata.get("ActionMetadata"), dict) else {}
    known: Dict[str, str] = {}
    if passes & {"data_tables", "view_template"} and (actions or "Template" in data):
        resolver = ctx["single"] or (
            ctx["factory"](ctx["instance_id"]) if ctx["factory"] and ctx["instance_id"] else None
        )
        getter = getattr(resolver, "get_map", None)
        try:
            known = (getter("data_table") or {}) if getter else {}
        except Exception as exc:  # noqa: BLE001 - listing failure must not mask the flow
            logger.warning("Data Table map unavailable: %s", exc)

    for action in actions:
        params = action.get("Parameters")
        if not isinstance(params, dict):
            continue
        if "modules" in passes and action.get("Type") == _FLOW_MODULE_ACTION:
            match = (
                _BARE_UUID_RE.match(params.get("FlowModuleId") or "")
                if isinstance(params.get("FlowModuleId"), str)
                else None
            )
            if match:
                name = _resolve_name(ctx, "contact_flow_module", match.group(1), None)
                params["FlowModuleId"] = _tokenise(ctx, "contact_flow_module", match.group(1), name)
        if (
            "hooks" in passes
            and action.get("Type") == _EVENT_HOOK_ACTION
            and isinstance(params.get("EventHooks"), dict)
        ):
            meta_entry = action_meta.get(action.get("Identifier", "")) or {}
            for hook_key, value in list(params["EventHooks"].items()):
                match = _BARE_UUID_RE.match(value) if isinstance(value, str) else None
                if not match:
                    continue
                is_view = meta_entry.get("useSetEventHook") is True or hook_key in _VIEW_EVENT_HOOK_KEYS
                token = "view" if is_view else "contact_flow"
                name = _resolve_name(ctx, token, match.group(1), None)
                params["EventHooks"][hook_key] = _tokenise(ctx, token, match.group(1), name) + match.group(2)
        if "data_tables" in passes:

            def walk(node: Any, key_hint: str = "") -> Any:
                if isinstance(node, dict):
                    return {k: walk(v, k) for k, v in node.items()}
                if isinstance(node, list):
                    return [walk(v, key_hint) for v in node]
                if not isinstance(node, str):
                    return node
                found = _BARE_UUID_RE.match(node)
                if not found:
                    return node
                uuid = found.group(1)
                name = known.get(uuid) or known.get(uuid.lower())
                if name:
                    return _tokenise(ctx, "data_table", uuid, name) + found.group(2)
                if _DATA_TABLE_KEY_RE.search(key_hint):
                    # Explicitly a Data Table reference: an unknown UUID is a real gap.
                    return _tokenise(
                        ctx, "data_table", uuid, _resolve_name(ctx, "data_table", uuid, None)
                    ) + found.group(2)
                return node

            action["Parameters"] = walk(action["Parameters"])

    if "view_template" in passes and "Template" in data and known:

        def repl(match: "re.Match[str]") -> str:
            uuid = match.group(0)
            name = known.get(uuid) or known.get(uuid.lower())
            return _tokenise(ctx, "data_table", uuid, name) if name else uuid

        data["Template"] = _map_strings(data["Template"], lambda s: _UUID_RE.sub(repl, s))
    return data


def _make_replacer(ctx: Dict[str, Any], entry: Dict[str, Any]) -> Callable[["re.Match[str]"], str]:
    """``re.sub`` callback for one registry entry.

    Joins the entry's ``key_groups`` with ``/`` into the key; for
    ``resolver: True`` entries the captured UUID is first resolved to a NAME
    against the instance the ARN itself points at (cross-instance refs).
    """

    def replace(match: "re.Match[str]") -> str:
        parts = [match.group(g) for g in entry["key_groups"]]
        raw_id: Optional[str] = None
        if entry.get("resolver"):
            raw_id = parts[0]
            arn_instance = _INSTANCE_IN_ARN_RE.search(match.group(0))
            parts = [_resolve_name(ctx, entry["token"], raw_id, arn_instance.group(1) if arn_instance else None)]
        return _tokenise(ctx, entry["token"], raw_id, "/".join(parts))

    return replace


def _registry_pass(data: Any, ctx: Dict[str, Any], tokens: Optional[List[str]] = None) -> Any:
    """Apply registry entries (in order) to every string; ``tokens`` limits the entries."""
    entries = [e for e in ARN_REGISTRY if tokens is None or e["token"] in tokens]

    def apply_all(text: str) -> str:
        if "arn:" not in text:
            return text
        for entry in entries:
            text = _build_pattern(entry["token"]).sub(_make_replacer(ctx, entry), text)
        return text

    return _map_strings(data, apply_all)


def _metadata_pass(data: Any, ctx: Dict[str, Any]) -> None:
    """Replace raw UUIDs already tokenised in Actions inside ``Metadata``.

    The console stores display references (``{"id": <uuid>, "text": <name>}``)
    in a tree parallel to ``Actions``. Leaving them raw makes the designer show
    the source environment's resources after import.
    """
    if not isinstance(data, dict) or not ctx["raw_to_placeholder"] or "Metadata" not in data:
        return
    mapping = ctx["raw_to_placeholder"]
    alternation = "|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True))
    pattern = re.compile(alternation, re.IGNORECASE)
    data["Metadata"] = _map_strings(data["Metadata"], lambda s: pattern.sub(lambda m: mapping[m.group(0).lower()], s))


# ==========================================================================
# Public API (18)
# ==========================================================================
def get_registry() -> List[Dict[str, Any]]:
    """Return a defensive copy of the registry (callers must not mutate it)."""
    return copy.deepcopy(ARN_REGISTRY)


def resolvable_types() -> List[str]:
    """Tokens whose captured UUID must be resolved to a Name."""
    return [entry["token"] for entry in ARN_REGISTRY if entry.get("resolver")]


def substitute_all_arns(
    content: Any,
    resolvers: Any = None,
    instance_id: Optional[str] = None,
    strict: Optional[bool] = None,
    resource_type: Optional[str] = None,
) -> Tuple[Any, Dict[str, int]]:
    """Run every pass and return ``(portable_content, counts_by_token)``.

    The view-template Data Table pass only runs for views (or when the type is
    unknown) - flow content has no ``Template`` and must not be scanned.
    """
    passes = _ALL_BARE_PASSES if resource_type in (None, "view") else _ALL_BARE_PASSES - {"view_template"}
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _registry_pass(_bare_uuid_passes(d, c, passes), c)
    )
    if ctx["counts"]:
        logger.info("ARN substitutions: %s", ctx["counts"])
    return data, ctx["counts"]


def substitute_lambda_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise Lambda function ARNs only.

    Lambda ARNs are external to Connect, so the captured function name (with
    any ``:alias``/``:version`` qualifier) is encoded verbatim - no lookup is
    needed and ``strict`` has no effect. The importer re-associates the
    function with the target instance; a flow pointing at a function that is
    not associated fails at runtime, not at import.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["lambda"]))
    return data, ctx["counts"].get("lambda", 0)


def substitute_queue_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise queue ARNs only (resolved to queue names).

    Queue UUIDs differ in every instance while queue names are kept identical
    by the Terraform queue module, so the name is the only portable key.
    Only ``STANDARD`` queues are listed; agent queues are per-user and are
    never referenced by ARN in shared flows.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["queue"]))
    return data, ctx["counts"].get("queue", 0)


def substitute_contact_flow_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise contact flow ARNs only (resolved to flow names).

    ``contact_flow_module`` must already have been applied (or be applied in
    the same registry pass ahead of this entry): a module ARN contains the
    ``flow-module/`` segment that a loose flow pattern would otherwise claim.
    Mutually-referencing flows are expected - the importer stubs and
    multi-passes them, so no ordering is required here.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["contact_flow"]))
    return data, ctx["counts"].get("contact_flow", 0)


def substitute_contact_flow_module_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise flow module ARNs only (resolved to module names).

    Module ARNs appear in ``InvokeFlowModule`` when a flow was saved through
    the API rather than the console; the console stores a bare UUID instead,
    which ``substitute_flow_module_ids`` handles. Both produce the same
    ``contact_flow_module`` token so the importer needs one code path.
    """
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["contact_flow_module"])
    )
    return data, ctx["counts"].get("contact_flow_module", 0)


def substitute_view_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise customer-managed view ARNs only.

    AWS-managed views (``aws_view``) share their ARN across instances and are
    handled by a separate, non-resolving registry entry; only customer-managed
    views carry an instance-specific UUID that needs a name lookup.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["view"]))
    return data, ctx["counts"].get("view", 0)


def substitute_lex_bot_alias_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise Lex V2 bot alias ARNs (key = ``BOT_ID/ALIAS_ID``).

    Both IDs are kept because a bot can expose several aliases (``live``,
    ``test``) and the alias, not the bot, is what the flow invokes. The
    importer maps the pair through ``ListBots(LexVersion=V2)`` on the target.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["lex_bot_alias"]))
    return data, ctx["counts"].get("lex_bot_alias", 0)


def substitute_user_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise user (agent) ARNs, resolved to usernames.

    Usernames come from the IdP (SAML/SCIM) and are identical across
    environments; user UUIDs are minted per instance. A user referenced by a
    flow but missing in the target is a data gap the importer reports.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["user"]))
    return data, ctx["counts"].get("user", 0)


def substitute_routing_profile_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise routing profile ARNs only.

    Routing profiles appear in ``UpdateContactRoutingBehavior`` blocks and in
    agent-transfer quick connects; both resolve through the same token.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["routing_profile"]))
    return data, ctx["counts"].get("routing_profile", 0)


def substitute_evaluation_form_arns(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise evaluation form ARNs, resolved to form titles.

    Evaluation forms have a ``Title`` rather than a ``Name``; the resolver
    spec reads that field so the placeholder still carries a stable key.
    """
    data, ctx = _run(content, resolvers, instance_id, strict, lambda d, c: _registry_pass(d, c, ["evaluation_form"]))
    return data, ctx["counts"].get("evaluation_form", 0)


def substitute_flow_module_ids(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise bare module UUIDs in ``InvokeFlowModule`` actions.

    The console writes ``FlowModuleId`` as a bare UUID (sometimes with a
    ``:$LATEST`` qualifier). A bare UUID carries no type, so it is only
    tokenised in this exact position; the qualifier is dropped because the
    importer re-appends what the target needs.
    """
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _bare_uuid_passes(d, c, frozenset({"modules"}))
    )
    return data, ctx["counts"].get("contact_flow_module", 0)


def substitute_data_table_ids(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise Data Table UUIDs inside flow action parameters.

    Any UUID matching a table listed in the instance is tokenised; an
    unknown UUID is only treated as a table when its parameter key names a
    data table, so unrelated UUIDs (contact attributes, correlation IDs) are
    never touched.
    """
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _bare_uuid_passes(d, c, frozenset({"data_tables"}))
    )
    return data, ctx["counts"].get("data_table", 0)


def substitute_view_template_data_table_ids(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise known Data Table UUIDs inside a view ``Template`` body.

    View templates are free-form JSON authored in the view designer, so only
    UUIDs that are *known* Data Tables in the instance are replaced - a
    guess here would corrupt the template.
    """
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _bare_uuid_passes(d, c, frozenset({"view_template"}))
    )
    return data, ctx["counts"].get("data_table", 0)


def substitute_event_hook_references(
    content: Any, resolvers: Any = None, instance_id: Optional[str] = None, strict: Optional[bool] = None
) -> Tuple[Any, int]:
    """Tokenise bare UUIDs under ``UpdateContactEventHooks``; returns total hooks tokenised.

    A hook targets either a view or a contact flow and the UUID alone does
    not say which: ``ActionMetadata.useSetEventHook`` or a
    ``DefaultAgentUI``/``DisconnectAgentUI`` key means view, anything else
    means flow. Hook values that are full ARNs are left to the registry pass.
    """
    data, ctx = _run(
        content, resolvers, instance_id, strict, lambda d, c: _bare_uuid_passes(d, c, frozenset({"hooks"}))
    )
    return data, ctx["counts"].get("view", 0) + ctx["counts"].get("contact_flow", 0)


def extract_substituted_variables(content: Any) -> List[Dict[str, str]]:
    """List every distinct placeholder in ``content`` with its decoded key.

    Used for the export summary and by the importer-side contract tests to
    prove every reference is resolvable. Tokens are matched longest-first so
    ``contact_flow_module_...`` is never split as ``contact_flow``.
    """
    text = content if isinstance(content, str) else json.dumps(content)
    tokens = sorted({e["token"] for e in ARN_REGISTRY}, key=len, reverse=True)
    seen: Dict[str, Dict[str, str]] = {}
    for match in _PLACEHOLDER_RE.finditer(text):
        placeholder, inner = match.group(0), match.group(1)
        if placeholder in seen:
            continue
        token = next((t for t in tokens if inner.startswith(t + "_") and len(inner) > len(t) + 1), None)
        if token is None:
            continue
        key = _decode(inner[len(token) + 1 :])
        if key is not None:
            seen[placeholder] = {"placeholder": placeholder, "token": token, "key": key}
    return list(seen.values())


def template_references(content: Any, module_settings: Any = None) -> Dict[str, Dict[str, Optional[str]]]:
    """The decoded ``references`` block of a template: ``{placeholder: {"type", "name"}}``.

    Covers every registry token, so a reviewer reads ``queue Sales`` in a Git
    diff or an approval instead of base64. Module settings live outside
    ``Content`` and are scanned too, because a module's interface can carry
    placeholders of its own. The block is informational - readers ignore it.
    """
    tokens = [entry["token"] for entry in ARN_REGISTRY]
    scanned = content if module_settings in (None, "") else [content, module_settings]
    return build_references(scanned, tokens)
