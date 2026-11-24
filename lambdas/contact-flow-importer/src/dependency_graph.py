# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Dependency Graph for Contact Flow Importer

Builds the dependency graph of a batch and a topological import order.
Edges come from ``MappingResolver.extract_contact_flow_dependencies`` (flow /
module / view placeholders, InvokeFlowModule metadata names, raw source refs
of batch resources), from module ``Settings`` placeholders, and from raw
SOURCE UUIDs that match another document's source ``resource_id``.
Dependencies are imported first so their real content - not just their stub
- exists when a dependant is published.

Cycles are normal in contact centres (A -> B -> A). Because phase 1 creates a
stub for every resource, every reference is already resolvable, so on a cycle
the topological sort falls back to a stable order (modules, then views, then
flows, alphabetical). Cycle members are logged for visibility, and references
to resources outside the batch are reported as *external* dependencies.

Responsibilities:
  - _node_key / _sort_key        : stable node identity and tie-break order
  - _document_dependencies       : typed refs of one document (resolver + settings)
  - _source_id_dependencies      : raw source IDs matching batch documents
  - _build_graph                 : nodes, edges and external references
  - _find_cycles                 : Tarjan strongly-connected components
  - _topological_sort            : Kahn's algorithm with stable cycle fallback
  - _dependency_levels           : depth per node (for the chart)
  - _render_dependency_chart     : human-readable import plan
  - _reverse_dependencies        : dependency -> dependants
  - _dependants_of               : transitive dependants of one node
  - _expand_with_dependencies    : pull transitive in-source deps into a request
  - _graph_stats                 : size of the plan
  - _order_documents             : documents in topological import order + info
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_DEPENDENCY_TYPES = ("contact_flow", "contact_flow_module", "view")
#: Tie-break priority: modules are leaf-like, views next, flows last.
_TYPE_PRIORITY = {"contact_flow_module": 0, "view": 1, "contact_flow": 2}
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

Graph = Dict[str, Any]


def _node_key(resource_type: str, name: str) -> str:
    """Node identity: ``<resource_type>:<name>`` (names are unique per type in Connect)."""
    return f"{resource_type}:{name}"


def _sort_key(key: str) -> Tuple[int, str]:
    """Stable tie-break: modules, views, flows; then case-insensitive name.

    Used whenever several nodes are equally ready, and as the cycle fallback,
    so two runs over the same batch always import in the same order -
    essential for comparing logs between environments.
    """
    resource_type, _, name = key.partition(":")
    return _TYPE_PRIORITY.get(resource_type, 9), name.lower()


def _document_dependencies(document: Dict[str, Any], resolver: Any) -> Set[str]:
    """Typed node keys one document references.

    The resolver does the heavy lifting (placeholders, metadata names, raw
    source refs) so the graph and the import use one definition of
    "depends on". Module ``Settings`` are scanned too: a default value can
    reference a flow or view.
    """
    deps: Set[str] = set()
    content = document.get("content")
    if resolver is not None and isinstance(content, dict):
        try:
            deps |= set(resolver.extract_contact_flow_dependencies(content))
        except Exception as exc:  # noqa: BLE001 - ordering must never fail the batch
            logger.warning("Dependency extraction failed for %s: %s", document.get("resource_name"), exc)
    settings = document.get("module_settings")
    if resolver is not None and settings:
        text = settings if isinstance(settings, str) else json.dumps(settings)
        for placeholder in resolver._find_placeholders(text):
            parsed = resolver._parse_placeholder(placeholder)
            if parsed and parsed[0] in _DEPENDENCY_TYPES:
                deps.add(_node_key(parsed[0], parsed[2]))
    deps.discard(_node_key(document["resource_type"], document["resource_name"]))
    return deps


def _source_id_dependencies(document: Dict[str, Any], source_ids: Dict[str, str]) -> Set[str]:
    """Node keys whose SOURCE resource ID appears raw in this document.

    Covers exports made with substitution disabled: the only link between
    two documents is then the raw source UUID one of them carries.
    """
    if not source_ids:
        return set()
    text = json.dumps(document.get("content"))
    found = set()
    for uuid in _UUID_RE.findall(text):
        key = source_ids.get(uuid.lower())
        if key:
            found.add(key)
    return found


def _build_graph(documents: List[Dict[str, Any]], resolver: Any = None) -> Graph:
    """``{"nodes", "edges", "external"}`` - edges point from dependant to dependency.

    Only resources in the batch become edges; references to anything else
    are kept as *external* so the chart shows what must already exist in the
    target (or will become a dummy).
    """
    nodes = {_node_key(d["resource_type"], d["resource_name"]): d for d in documents}
    source_ids = {
        d["source_resource_id"].lower(): _node_key(d["resource_type"], d["resource_name"])
        for d in documents
        if d.get("source_resource_id")
    }
    edges: Dict[str, Set[str]] = {key: set() for key in nodes}
    external: Dict[str, Set[str]] = {key: set() for key in nodes}
    for key, document in nodes.items():
        for dep_key in _document_dependencies(document, resolver):
            if dep_key == key:
                continue
            if dep_key in nodes:
                edges[key].add(dep_key)
            else:
                external[key].add(dep_key)
        for dep_key in _source_id_dependencies(document, source_ids):
            if dep_key != key:
                edges[key].add(dep_key)
    return {"nodes": nodes, "edges": edges, "external": external}


def _find_cycles(graph: Graph) -> List[List[str]]:
    """Strongly connected components with more than one node (Tarjan).

    Reported for visibility only - the stub phase makes cycles importable -
    but a cycle that keeps growing is usually a design smell worth seeing.
    """
    edges: Dict[str, Set[str]] = graph["edges"]
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    cycles: List[List[str]] = []
    counter = [0]

    def strongconnect(node: str) -> None:
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for dep in sorted(edges.get(node, ()), key=_sort_key):
            if dep not in index:
                strongconnect(dep)
                low[node] = min(low[node], low[dep])
            elif dep in on_stack:
                low[node] = min(low[node], index[dep])
        if low[node] == index[node]:
            component = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node:
                    break
            if len(component) > 1:
                cycles.append(sorted(component, key=_sort_key))

    for node in sorted(edges, key=_sort_key):
        if node not in index:
            strongconnect(node)
    return cycles


def _topological_sort(graph: Graph) -> Tuple[List[str], List[List[str]]]:
    """Topological order (dependencies first) via Kahn's algorithm, stable on cycles.

    When no node is ready the remaining nodes form (or depend on) a cycle;
    the stub phase already guarantees resolvability, so the first remaining
    node in ``_sort_key`` order is taken and the topological sort continues.
    """
    edges: Dict[str, Set[str]] = graph["edges"]
    remaining = {node: set(deps) for node, deps in edges.items()}
    order: List[str] = []
    fallbacks = 0
    while remaining:
        ready = sorted((n for n, deps in remaining.items() if not deps), key=_sort_key)
        if not ready:
            ready = [sorted(remaining, key=_sort_key)[0]]
            fallbacks += 1
        for node in ready:
            order.append(node)
            remaining.pop(node, None)
        for deps in remaining.values():
            deps.difference_update(ready)
    cycles = _find_cycles(graph)
    if cycles:
        logger.warning(
            "Dependency cycle(s) detected; topological order uses %s stable fallback step(s) (stubs resolve them): %s",
            fallbacks,
            cycles,
        )
    return order, cycles


def _dependency_levels(graph: Graph, order: List[str]) -> Dict[str, int]:
    """Depth of each node (0 = no in-batch dependencies); cycle members share a level."""
    levels: Dict[str, int] = {}
    for node in order:
        deps = [levels[d] for d in graph["edges"].get(node, ()) if d in levels]
        levels[node] = (max(deps) + 1) if deps else 0
    return levels


def _render_dependency_chart(graph: Graph, order: List[str]) -> str:
    """Human-readable chart for the logs: ``  1. [L0] contact_flow:A -> [module:B]``.

    One line per resource in import order, its depth, in-batch dependencies
    and external references - the first thing to read when a batch
    imports in a surprising order.
    """
    levels = _dependency_levels(graph, order)
    lines = []
    for position, node in enumerate(order, start=1):
        deps = sorted(graph["edges"].get(node, ()), key=_sort_key)
        external = sorted(graph.get("external", {}).get(node, ()), key=_sort_key)
        line = f"{position:>3}. [L{levels.get(node, 0)}] {node}"
        if deps:
            line += f" -> {deps}"
        if external:
            line += f" (external: {external})"
        lines.append(line)
    return "\n".join(lines)


def _reverse_dependencies(graph: Graph) -> Dict[str, Set[str]]:
    """``dependency -> {dependants}`` (the edges reversed)."""
    reverse: Dict[str, Set[str]] = {key: set() for key in graph["nodes"]}
    for node, deps in graph["edges"].items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(node)
    return reverse


def _dependants_of(graph: Graph, key: str, reverse: Optional[Dict[str, Set[str]]] = None) -> List[str]:
    """Every resource that (transitively) depends on ``key``, sorted.

    Logged with a terminal failure so an operator sees the blast radius:
    "module X failed - 12 flows reference it and now carry its stub".
    """
    reverse = reverse if reverse is not None else _reverse_dependencies(graph)
    seen: Set[str] = set()
    queue = list(reverse.get(key, ()))
    while queue:
        node = queue.pop()
        if node in seen or node == key:
            continue
        seen.add(node)
        queue.extend(reverse.get(node, ()))
    return sorted(seen, key=_sort_key)


def _expand_with_dependencies(
    selected: List[Dict[str, Any]], available: List[Dict[str, Any]], resolver: Any = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Add every transitive in-source dependency of ``selected`` from ``available``.

    Importing a single flow whose new version invokes a module that does not
    exist in the target yet would resolve that module to a dummy; pulling the
    module (and its own dependencies) into the batch avoids it. Returns
    ``(documents, added_node_keys)``.
    """
    graph = _build_graph(available, resolver)
    wanted = [_node_key(d["resource_type"], d["resource_name"]) for d in selected]
    seen: Set[str] = set(wanted)
    queue = list(wanted)
    while queue:
        node = queue.pop()
        for dep in graph["edges"].get(node, ()):
            if dep not in seen:
                seen.add(dep)
                queue.append(dep)
    added = sorted(seen - set(wanted), key=_sort_key)
    if added:
        logger.info("Added %s dependency(ies) to the requested import: %s", len(added), added)
    documents = list(selected) + [graph["nodes"][key] for key in added if key in graph["nodes"]]
    return documents, added


def _graph_stats(graph: Graph, order: List[str]) -> Dict[str, Any]:
    """Size of the import plan - logged so slow batches can be explained."""
    levels = _dependency_levels(graph, order)
    edges = sum(len(deps) for deps in graph["edges"].values())
    external = sum(len(deps) for deps in graph.get("external", {}).values())
    return {
        "nodes": len(graph["nodes"]),
        "edges": edges,
        "external_refs": external,
        "max_depth": max(levels.values()) if levels else 0,
    }


def _order_documents(
    documents: List[Dict[str, Any]], resolver: Any = None
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Documents in topological import order plus ``{"order","cycles","chart","external","stats"}``.

    Called once per batch (pass 1); later passes keep this order for the
    keys still pending, so each pass imports dependencies before dependants.
    """
    graph = _build_graph(documents, resolver)
    order, cycles = _topological_sort(graph)
    chart = _render_dependency_chart(graph, order)
    external = {k: sorted(v) for k, v in graph["external"].items() if v}
    stats = _graph_stats(graph, order)
    logger.info(
        "Import order (%s resource(s), %s edge(s), depth %s, %s cycle(s)):\n%s",
        stats["nodes"],
        stats["edges"],
        stats["max_depth"],
        len(cycles),
        chart,
    )
    return [graph["nodes"][key] for key in order], {
        "order": order,
        "cycles": cycles,
        "chart": chart,
        "external": external,
        "stats": stats,
        "graph": graph,
    }
