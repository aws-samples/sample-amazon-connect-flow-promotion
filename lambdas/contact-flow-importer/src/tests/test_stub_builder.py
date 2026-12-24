# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_stub_builder.py - Phase-1 stubs: one terminal block valid for the resource's type

Regressions locked down:
* A whisper or hold stub ending in ``DisconnectParticipant`` is rejected by
  the validator; those types must hand control back with ``EndFlowExecution``.
* A stub created as ``CONTACT_FLOW`` for an ``AGENT_HOLD`` export could never
  take the real content; stubs are created with the export's specific type,
  even when a same-named flow of another type exists.
* A duplicate on stub creation is answered with a TYPE-SCOPED re-lookup, never
  a blind retry of the create.
"""

import json
import os
import sys

import pytest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

from stub_builder import _STUB_MARKER, _TERMINAL_ACTION_BY_TYPE  # noqa: E402
from test_mapping_resolver import (  # noqa: E402,F401  (fixtures are used by name)
    ALL_TYPES,
    _action,
    _doc,
    _env,
    _err,
    _flow,
    connect,
    fake,
    resolver,
)
from utils.errors import FlowValidationError  # noqa: E402

_FIXTURES = (_env, connect, fake, resolver)  # imported for pytest; _env is autouse
_RETURNING_TYPES = {"CUSTOMER_HOLD", "CUSTOMER_WHISPER", "AGENT_HOLD", "AGENT_WHISPER", "OUTBOUND_WHISPER"}


# ============================================================================ stub content
@pytest.mark.parametrize("flow_type", ALL_TYPES)
def test_flow_stub_has_one_terminal_block_valid_for_its_type(resolver, flow_type):
    stub = resolver._build_contact_flow_stub("X", flow_type)
    expected = "EndFlowExecution" if flow_type in _RETURNING_TYPES else "DisconnectParticipant"
    assert [a["Type"] for a in stub["Actions"]] == [expected]
    assert stub["StartAction"] == stub["Actions"][0]["Identifier"]
    assert stub["Metadata"]["description"] == _STUB_MARKER and resolver.is_stub_content(stub)


def test_every_flow_type_has_a_terminal_block_and_identifiers_are_deterministic(resolver, caplog):
    assert sorted(_TERMINAL_ACTION_BY_TYPE) == sorted(ALL_TYPES)
    pairs = [(n, t) for n in ("A", "B") for t in ("CONTACT_FLOW", "AGENT_HOLD")]
    ids = {resolver._build_contact_flow_stub(n, t)["StartAction"] for n, t in pairs}
    assert len(ids) == 4  # distinct per (type, name)
    assert resolver._build_contact_flow_stub("A", "AGENT_HOLD") == resolver._build_contact_flow_stub("A", "AGENT_HOLD")
    unknown = resolver._build_contact_flow_stub("A", "SOMETHING_NEW")
    assert unknown["Actions"][0]["Type"] == "DisconnectParticipant" and "Unknown ContactFlowType" in caplog.text


def test_module_and_view_stub_shapes(resolver):
    module = resolver._build_module_stub("M")
    assert [a["Type"] for a in module["Actions"]] == ["EndFlowModuleExecution"] and resolver.is_stub_content(module)
    view = resolver._build_view_stub(["Submit", " ", "Cancel", "Submit", 3])
    assert view == {"Version": "2021-09-10", "Actions": ["Cancel", "Submit"], "Template": {}}


@pytest.mark.parametrize(
    "resource_type, name, message",
    [
        ("contact_flow", "", "empty resource name"),
        ("contact_flow", " Main", "leading/trailing whitespace"),
        ("contact_flow", "a" * 128, "exceeds 127"),
        ("contact_flow_module", "m" * 128, "exceeds 127"),
        ("view", "v" * 513, "exceeds 512"),
        ("contact_flow", "Main\x01", "control characters"),
    ],
)
def test_stub_names_are_validated_before_any_api_call(resolver, resource_type, name, message):
    document = {"resource_type": resource_type, "resource_name": name, "type": "CONTACT_FLOW", "content": {}}
    with pytest.raises(FlowValidationError, match=message):
        resolver._build_stub_for_document(document)


def test_long_view_name_within_its_limit_is_accepted(resolver):
    document = {"resource_type": "view", "resource_name": "v" * 512, "content": {"Actions": ["Go"]}}
    assert resolver._build_stub_for_document(document)["content"]["Actions"] == ["Go"]


def test_is_stub_content_accepts_json_and_rejects_real_flows(resolver):
    stub = resolver._build_contact_flow_stub("X", "CONTACT_FLOW")
    assert resolver.is_stub_content(json.dumps(stub))
    assert not resolver.is_stub_content("{not json")
    assert not resolver.is_stub_content(["not", "a", "flow"])
    two_blocks = dict(stub, Actions=stub["Actions"] * 2)
    assert not resolver.is_stub_content(two_blocks)
    not_terminal = dict(stub, Actions=[dict(stub["Actions"][0], Type="TransferToFlow")])
    assert not resolver.is_stub_content(not_terminal)


# ============================================================================ creation
def test_flow_stub_created_with_its_specific_type_beside_a_same_named_flow(resolver, fake):
    fake.add_flow("Hold", "CONTACT_FLOW")
    document = _doc("Hold", _flow([_action("e", "EndFlowExecution", {})]), flow_type="AGENT_HOLD")
    stub = resolver._autocreate_contact_flow_stub(document)
    assert stub["status"] == "stub_created"
    create = fake.calls_to("create_contact_flow")[-1]
    assert create["Type"] == "AGENT_HOLD" and _STUB_MARKER in create["Content"]
    assert "creating a separate AGENT_HOLD stub" in " ".join(resolver._report["warnings"])
    assert resolver._load_connect_flows()["Hold"]["by_type"]["AGENT_HOLD"]["id"] == stub["id"]
    again = resolver._autocreate_contact_flow_stub(document)
    assert again["status"] == "exists" and len(fake.calls_to("create_contact_flow")) == 1
    assert [s["status"] for s in resolver._stubs] == ["stub_created"]


def test_duplicate_on_stub_creation_is_a_type_scoped_relookup(resolver, fake):
    fake.add_flow("Dup", "CONTACT_FLOW")
    hold = _doc("Dup", _flow([]), flow_type="AGENT_HOLD")
    with pytest.raises(FlowValidationError, match="exists in target as CONTACT_FLOW, export is AGENT_HOLD"):
        resolver._handle_duplicate_flow(hold, _err("DuplicateResourceException"))
    found = fake.add_flow("Dup", "AGENT_HOLD")
    assert resolver._handle_duplicate_flow(hold, _err("DuplicateResourceException"))["Id"] == found["Id"]
    assert resolver._handle_duplicate_flow(hold, {"Id": "known"}) == {"Id": "known"}
    with pytest.raises(Exception, match="ThrottlingException"):
        resolver._handle_duplicate_flow(hold, _err("ThrottlingException"))


def test_module_and_view_stubs_are_created_with_their_interface(resolver, fake):
    settings = json.dumps({"InputParameters": [{"Name": "pin", "Type": "String"}]})
    module = _doc("MOD", _flow([]), "contact_flow_module", module_settings=settings)
    assert resolver._autocreate_contact_flow_module_stub(module)["status"] == "stub_created"
    created = fake.calls_to("create_contact_flow_module")[-1]
    assert json.loads(created["Settings"]) == json.loads(settings) and _STUB_MARKER in created["Content"]
    view = _doc("V", {"Actions": ["Submit"], "Template": {"Body": "x"}}, "view")
    assert resolver._autocreate_view_stub(view)["status"] == "stub_created"
    assert fake.calls_to("create_view")[-1]["Content"] == {"Template": "{}", "Actions": ["Submit"]}
    assert resolver._autocreate_view_stub(view)["status"] == "exists"


def test_stub_summary_lists_only_stubs_never_overwritten(resolver, fake, caplog):
    for name in ("A", "B"):
        resolver._autocreate_contact_flow_stub(_doc(name, _flow([])))
    fake.add_flow("C")
    resolver._autocreate_contact_flow_stub(_doc("C", _flow([])))  # existed: never a leftover
    leftovers = resolver._stub_summary(["contact_flow:A"])
    assert [s["resource_name"] for s in leftovers] == ["B"]
    assert "Resource left as stub: contact_flow B" in caplog.text
