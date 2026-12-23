# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_dependency_graph.py - Import order: dependencies first, stable on ties and cycles

Regressions locked down:
* Two runs over the same batch must import in the same order (logs between
  environments are compared line by line), so ties break modules -> views ->
  flows, then case-insensitive name, and a cycle falls back to the same order.
* A failing dependency extraction must never fail the batch.
"""

import json
import os
import sys

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from dependency_graph import (  # noqa: E402
    _build_graph,
    _dependants_of,
    _document_dependencies,
    _expand_with_dependencies,
    _find_cycles,
    _graph_stats,
    _order_documents,
    _render_dependency_chart,
    _topological_sort,
)
from test_mapping_resolver import (  # noqa: E402,F401  (fixtures are used by name)
    PH,
    _action,
    _doc,
    _env,
    _flow,
    _transfer_flow,
    connect,
    fake,
    resolver,
)

_FIXTURES = (_env, connect, fake, resolver)  # imported for pytest; _env is autouse
SOURCE_Y = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _invoke(module_name, then=None):
    return _action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", module_name)}, then)


def _transfer_to(identifier, flow_name, then=None):
    return _action(identifier, "TransferToFlow", {"ContactFlowId": PH("contact_flow", flow_name)}, then)


def _names(documents):
    return [f"{d['resource_type']}:{d['resource_name']}" for d in documents]


def test_dependencies_first_and_ties_break_by_type_then_name(resolver):
    documents = [
        _doc("main", _flow([_invoke("Auth", "t"), _transfer_to("t", "queue-flow")])),
        _doc("queue-flow", _flow([])),
        _doc("Alpha", _flow([])),
        _doc("Form", {"Actions": [], "Template": {}}, "view"),
        _doc("beta", _flow([]), "contact_flow_module"),
        _doc("Auth", _flow([]), "contact_flow_module"),
    ]
    ordered, info = _order_documents(documents, resolver)
    assert _names(ordered) == [
        "contact_flow_module:Auth",
        "contact_flow_module:beta",
        "view:Form",
        "contact_flow:Alpha",
        "contact_flow:queue-flow",
        "contact_flow:main",
    ]
    assert info["cycles"] == [] and info["order"] == _names(ordered)
    assert _order_documents(list(reversed(documents)), resolver)[1]["order"] == info["order"]  # input order irrelevant


def test_cycle_is_reported_and_broken_in_a_stable_order(resolver):
    documents = [
        _doc("A", _transfer_flow("B")),
        _doc("B", _transfer_flow("C")),
        _doc("C", _transfer_flow("A")),
        _doc("D", _transfer_flow("A")),
    ]
    graph = _build_graph(documents, resolver)
    order, cycles = _topological_sort(graph)
    assert cycles == [["contact_flow:A", "contact_flow:B", "contact_flow:C"]] == _find_cycles(graph)
    assert order == ["contact_flow:A", "contact_flow:C", "contact_flow:D", "contact_flow:B"]
    assert sorted(order) == sorted(graph["nodes"])  # every node exactly once


def test_self_reference_external_refs_settings_and_raw_source_ids(resolver):
    settings = json.dumps({"InputParameters": [{"Name": "q", "DefaultValue": PH("contact_flow", "Target")}]})
    documents = [
        _doc("Self", _flow([_transfer_to("s", "Self", "g"), _transfer_to("g", "Ghost")])),
        _doc("MOD", _flow([]), "contact_flow_module", module_settings=settings),
        _doc("Target", _flow([])),
        _doc("X", _flow([_action("r", "TransferToFlow", {"ContactFlowId": SOURCE_Y})])),
        _doc("Y", _flow([]), resource_id=SOURCE_Y),
    ]
    graph = _build_graph(documents, resolver)
    assert graph["edges"]["contact_flow:Self"] == set()  # a flow never depends on itself
    assert graph["external"]["contact_flow:Self"] == {"contact_flow:Ghost"}  # outside the batch: not an edge
    assert graph["edges"]["contact_flow_module:MOD"] == {"contact_flow:Target"}  # from module Settings
    assert graph["edges"]["contact_flow:X"] == {"contact_flow:Y"}  # raw SOURCE id of another document


def test_dependants_expansion_levels_chart_and_stats(resolver):
    documents = [
        _doc("X", _transfer_flow("Y")),
        _doc("Y", _flow([_invoke("Z")])),
        _doc("Z", _flow([]), "contact_flow_module"),
        _doc("W", _transfer_flow("Outside")),
    ]
    graph = _build_graph(documents, resolver)
    assert _dependants_of(graph, "contact_flow_module:Z") == ["contact_flow:X", "contact_flow:Y"]
    assert _dependants_of(graph, "contact_flow:X") == []
    expanded, added = _expand_with_dependencies([documents[0]], documents, resolver)
    assert added == ["contact_flow_module:Z", "contact_flow:Y"]
    assert _names(expanded) == ["contact_flow:X", "contact_flow_module:Z", "contact_flow:Y"]
    order, _ = _topological_sort(graph)
    chart = _render_dependency_chart(graph, order).splitlines()
    assert chart[0] == "  1. [L0] contact_flow_module:Z"
    assert "[L2] contact_flow:X -> ['contact_flow:Y']" in chart[-1]
    assert any("(external: ['contact_flow:Outside'])" in line for line in chart)
    assert _graph_stats(graph, order) == {"nodes": 4, "edges": 2, "external_refs": 1, "max_depth": 2}


def test_failed_dependency_extraction_degrades_to_no_edges(caplog):
    class BrokenResolver:
        def extract_contact_flow_dependencies(self, content):
            raise ValueError("boom")

        def _find_placeholders(self, text):
            return []

    document = {"resource_type": "contact_flow", "resource_name": "F", "content": {"Actions": []}}
    assert _document_dependencies(document, BrokenResolver()) == set()
    assert "Dependency extraction failed for F: boom" in caplog.text
    ordered, info = _order_documents([document], BrokenResolver())
    assert info["order"] == ["contact_flow:F"] and ordered == [document]
