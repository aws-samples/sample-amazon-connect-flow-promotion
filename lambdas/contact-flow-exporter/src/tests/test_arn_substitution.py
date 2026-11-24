# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_arn_substitution.py — Tests for the registry-driven substitution engine

Locks down the exporter half of the exporter/importer contract: every one of
the 29 registry entries tokenises its example ARN with its OWN token (an
ordering bug once let ``contact_flow`` swallow ``flow-module`` ARNs, and
``bedrock_agent`` swallow agent aliases), ``{instance_id}`` matches any
instance, strict mode raises ``UnresolvedResourceError`` instead of exporting
a source-environment UUID, and bare UUIDs (modules, event hooks, Data Tables,
ActionMetadata) are tokenised by position.
"""

import json
import re

import pytest

import arn_substitution as subs
from arn_substitution import (
    UnresolvedResourceError,
    extract_substituted_variables,
    get_registry,
    resolvable_types,
    substitute_all_arns,
    substitute_contact_flow_arns,
    substitute_contact_flow_module_arns,
    substitute_data_table_ids,
    substitute_evaluation_form_arns,
    substitute_event_hook_references,
    substitute_flow_module_ids,
    substitute_lambda_arns,
    substitute_lex_bot_alias_arns,
    substitute_queue_arns,
    substitute_routing_profile_arns,
    substitute_user_arns,
    substitute_view_arns,
    substitute_view_template_data_table_ids,
)
from resource_types import ARN_REGISTRY
from conftest import ACCT, IID, OTHER_IID, REGION, FakeResolver, connect_arn

encode_value = subs._encode
decode_value = subs._decode
make_placeholder = subs._make_placeholder

QID = "aaaaaaaa-0000-0000-0000-000000000001"
FID = "aaaaaaaa-0000-0000-0000-000000000002"
MID = "aaaaaaaa-0000-0000-0000-000000000003"
VID = "aaaaaaaa-0000-0000-0000-000000000004"
DTID = "aaaaaaaa-0000-0000-0000-000000000005"
UID = "aaaaaaaa-0000-0000-0000-000000000006"
RPID = "aaaaaaaa-0000-0000-0000-000000000007"
EFID = "aaaaaaaa-0000-0000-0000-000000000008"


def _echo_resolver():
    class Echo(FakeResolver):
        def resolve(self, resource_type, resource_id):
            return f"{resource_type}-{resource_id[:8]}"

    return Echo()


def _resolver():
    return FakeResolver(
        {
            "queue": {QID: "Sales Queue"},
            "contact_flow": {FID: "Main_Inbound_Flow"},
            "contact_flow_module": {MID: "MOD-Auth"},
            "view": {VID: "Customer-Profile-View"},
            "data_table": {DTID: "Holidays"},
            "user": {UID: "jane.doe"},
            "routing_profile": {RPID: "Basic Routing"},
            "evaluation_form": {EFID: "QA Form"},
        }
    )


def _decode_single(text):
    found = extract_substituted_variables(text)
    assert len(found) == 1, found
    return found[0]


# --------------------------------------------------------------- encoding
def test_encode_decode_round_trip_and_safe_alphabet():
    for value in ["a", "ab", "abc", "Sales Queue/€", "x" * 50, "BOT1234567/ALIAS12345", "??>", "???"]:
        encoded = encode_value(value)
        assert re.fullmatch(r"[A-Za-z0-9_]+", encoded), value
        assert decode_value(encoded) == value
    assert "_plus_" in encode_value("??>")  # base64 "Pz8+"
    assert "_slash_" in encode_value("???")  # base64 "Pz8/"
    assert "_eq_" in encode_value("a")  # base64 "YQ=="
    assert decode_value("!!not-base64!!") is None


# --------------------------------------------------------------- registry
def test_registry_has_29_unique_entries():
    tokens = [e["token"] for e in ARN_REGISTRY]
    assert len(tokens) == 29
    assert len(set(tokens)) == 29


def test_registry_ordering_specific_before_general():
    tokens = [e["token"] for e in ARN_REGISTRY]
    assert tokens.index("contact_flow_module") < tokens.index("contact_flow")
    assert tokens.index("bedrock_agent_alias") < tokens.index("bedrock_agent")


def test_registry_covers_required_tokens():
    required = {
        "lambda",
        "lex_bot_alias",
        "bedrock_agent_alias",
        "bedrock_agent",
        "sns_topic",
        "sqs_queue",
        "kinesis_stream",
        "firehose",
        "s3_bucket",
        "wisdom_knowledge_base",
        "wisdom_assistant",
        "cases_domain",
        "contact_flow_module",
        "contact_flow",
        "queue",
        "routing_profile",
        "user",
        "evaluation_form",
        "hours_of_operation",
        "quick_connect",
        "prompt",
        "security_profile",
        "task_template",
        "view",
        "aws_view",
        "agent_status",
        "phone_number",
        "integration_association",
    }
    assert required <= {e["token"] for e in ARN_REGISTRY}


def test_get_registry_is_defensive_copy_and_resolvable_types():
    reg = get_registry()
    reg[0]["token"] = "mutated"
    assert ARN_REGISTRY[0]["token"] == "lambda"
    types = resolvable_types()
    assert "queue" in types and "contact_flow" in types
    assert "lambda" not in types and "s3_bucket" not in types


def test_instance_placeholder_renders_generic_uuid():
    rendered = subs._build_pattern("queue").pattern
    assert "{instance_id}" not in rendered
    assert IID not in rendered
    assert re.search(rendered, connect_arn("queue", QID, OTHER_IID))


@pytest.mark.parametrize("entry", ARN_REGISTRY, ids=[e["token"] for e in ARN_REGISTRY])
def test_every_registry_entry_substitutes_its_example(entry):
    content = {"Actions": [{"Identifier": "x", "Type": "T", "Parameters": {"Ref": entry["example"]}}]}
    out, counts = substitute_all_arns(content, resolvers=_echo_resolver(), strict=True)
    value = out["Actions"][0]["Parameters"]["Ref"]
    assert entry["example"] not in value
    found = _decode_single(value)
    assert found["token"] == entry["token"]
    assert counts == {entry["token"]: 1}


# --------------------------------------------------------------- engine behaviour
def test_resolver_entries_encode_name_not_uuid():
    out, _ = substitute_all_arns({"Ref": connect_arn("queue", QID)}, resolvers=_resolver(), strict=True)
    assert out["Ref"] == make_placeholder("queue", "Sales Queue")


def test_cross_instance_arn_is_tokenised_via_that_instances_resolver():
    out, counts = substitute_all_arns({"Ref": connect_arn("queue", QID, OTHER_IID)}, resolvers=_resolver(), strict=True)
    assert counts == {"queue": 1}
    assert OTHER_IID not in json.dumps(out)
    seen = []

    def factory(iid):
        seen.append(iid)
        return FakeResolver({"queue": {QID: "Q"}})

    substitute_all_arns({"Ref": connect_arn("queue", QID, OTHER_IID)}, resolvers=factory, instance_id=IID, strict=True)
    assert seen == [OTHER_IID]


def test_strict_mode_raises_on_unresolved(monkeypatch):
    with pytest.raises(UnresolvedResourceError) as info:
        substitute_all_arns(
            {"Ref": connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000")}, resolvers=FakeResolver(), strict=True
        )
    assert info.value.token == "queue"
    monkeypatch.setenv("STRICT_ARN_SUBSTITUTION", "true")  # env default path
    with pytest.raises(UnresolvedResourceError):
        substitute_all_arns({"Ref": connect_arn("prompt", QID)}, resolvers=FakeResolver())


def test_non_strict_encodes_raw_uuid(monkeypatch, caplog):
    monkeypatch.setenv("STRICT_ARN_SUBSTITUTION", "false")
    out, counts = substitute_all_arns({"Ref": connect_arn("queue", QID)}, resolvers=FakeResolver())
    assert out["Ref"] == make_placeholder("queue", QID)
    assert counts == {"queue": 1}
    assert "non-strict" in caplog.text


def test_view_qualifier_kept_outside_token():
    out, _ = substitute_all_arns(
        {"ViewResource": connect_arn("view", VID) + ":$LATEST"}, resolvers=_resolver(), strict=True
    )
    assert out["ViewResource"] == make_placeholder("view", "Customer-Profile-View") + ":$LATEST"


def test_module_arn_not_consumed_by_contact_flow_entry():
    out, counts = substitute_all_arns({"Ref": connect_arn("flow-module", MID)}, resolvers=_resolver(), strict=True)
    assert counts == {"contact_flow_module": 1}


def test_lex_bot_alias_key_is_bot_and_alias():
    arn = f"arn:aws:lex:{REGION}:{ACCT}:bot-alias/ABCDEFGHIJ/TSTALIASID"
    out, count = substitute_lex_bot_alias_arns({"LexV2Bot": {"AliasArn": arn}})
    assert count == 1
    assert _decode_single(out)["key"] == "ABCDEFGHIJ/TSTALIASID"


def test_json_string_content_and_multiple_arns_per_string():
    raw = json.dumps({"Ref": f"arn:aws:lambda:{REGION}:{ACCT}:function:fn"})
    out, counts = substitute_all_arns(raw, resolvers=_resolver())
    assert isinstance(out, str)
    assert counts == {"lambda": 1}
    text = f"{connect_arn('queue', QID)} and {connect_arn('contact-flow', FID)}"
    _, counts = substitute_all_arns({"t": text}, resolvers=_resolver(), strict=True)
    assert counts == {"queue": 1, "contact_flow": 1}


def test_substitution_is_idempotent_and_does_not_mutate_input():
    content = {"Ref": connect_arn("queue", QID), "L": f"arn:aws:lambda:{REGION}:{ACCT}:function:fn"}
    once, _ = substitute_all_arns(content, resolvers=_resolver(), strict=True)
    twice, counts = substitute_all_arns(once, resolvers=_resolver(), strict=True)
    assert once == twice and counts == {}
    assert content["Ref"] == connect_arn("queue", QID)


# --------------------------------------------------------------- single-type wrappers
def test_single_type_wrappers():
    cases = [
        (substitute_queue_arns, "queue", QID, "Sales Queue"),
        (substitute_contact_flow_arns, "contact-flow", FID, "Main_Inbound_Flow"),
        (substitute_contact_flow_module_arns, "flow-module", MID, "MOD-Auth"),
        (substitute_view_arns, "view", VID, "Customer-Profile-View"),
        (substitute_user_arns, "agent", UID, "jane.doe"),
        (substitute_routing_profile_arns, "routing-profile", RPID, "Basic Routing"),
        (substitute_evaluation_form_arns, "evaluation-form", EFID, "QA Form"),
    ]
    for func, segment, rid, name in cases:
        out, count = func({"Ref": connect_arn(segment, rid)}, resolvers=_resolver(), strict=True)
        assert count == 1, func.__name__
        assert _decode_single(out)["key"] == name


def test_single_type_wrapper_ignores_other_types():
    content = {"Q": connect_arn("queue", QID), "L": f"arn:aws:lambda:{REGION}:{ACCT}:function:fn"}
    out, count = substitute_lambda_arns(content)
    assert count == 1
    assert out["Q"] == connect_arn("queue", QID)


# --------------------------------------------------------------- bare UUID passes
def _flow(actions, action_meta=None):
    return {
        "Version": "2019-10-30",
        "StartAction": actions[0]["Identifier"],
        "Actions": actions,
        "Metadata": {"ActionMetadata": action_meta or {}},
    }


def test_flow_module_ids_tokenised_and_qualifier_dropped():
    content = _flow(
        [
            {
                "Identifier": "a1",
                "Type": "InvokeFlowModule",
                "Parameters": {"FlowModuleId": MID + ":$LATEST"},
                "Transitions": {},
            }
        ]
    )
    out, count = substitute_flow_module_ids(content, resolvers=_resolver(), strict=True)
    assert count == 1
    assert out["Actions"][0]["Parameters"]["FlowModuleId"] == make_placeholder("contact_flow_module", "MOD-Auth")


def test_flow_module_metadata_retokenised():
    content = _flow(
        [{"Identifier": "a1", "Type": "InvokeFlowModule", "Parameters": {"FlowModuleId": MID}}],
        {"a1": {"parameters": {"FlowModuleId": {"id": MID, "displayName": "MOD-Auth"}}}},
    )
    out, _ = substitute_all_arns(content, resolvers=_resolver(), strict=True)
    meta = out["Metadata"]["ActionMetadata"]["a1"]["parameters"]["FlowModuleId"]
    assert meta["id"] == make_placeholder("contact_flow_module", "MOD-Auth")
    assert MID not in json.dumps(out)


def test_arn_resolved_uuid_also_retokenised_in_metadata():
    content = _flow(
        [
            {
                "Identifier": "a1",
                "Type": "UpdateContactTargetQueue",
                "Parameters": {"QueueId": connect_arn("queue", QID)},
            }
        ],
        {"a1": {"queue": {"id": QID, "text": "Sales Queue"}}},
    )
    out, _ = substitute_all_arns(content, resolvers=_resolver(), strict=True)
    assert out["Metadata"]["ActionMetadata"]["a1"]["queue"]["id"] == make_placeholder("queue", "Sales Queue")


@pytest.mark.parametrize(
    "hook_key,meta,expected_token",
    [
        ("DefaultAgentUI", {}, "view"),
        ("DisconnectAgentUI", {}, "view"),
        ("CustomerQueue", {"useSetEventHook": True}, "view"),
        ("OnContactAcw", {}, "contact_flow"),
        ("CustomerRemaining", {"useSetEventHook": False}, "contact_flow"),
    ],
)
def test_event_hook_classification(hook_key, meta, expected_token):
    rid = VID if expected_token == "view" else FID
    content = _flow(
        [{"Identifier": "h1", "Type": "UpdateContactEventHooks", "Parameters": {"EventHooks": {hook_key: rid}}}],
        {"h1": meta},
    )
    out, count = substitute_event_hook_references(content, resolvers=_resolver(), strict=True)
    assert count == 1
    assert _decode_single(out["Actions"][0]["Parameters"]["EventHooks"][hook_key])["token"] == expected_token


def test_event_hook_arn_values_handled_by_registry():
    content = _flow(
        [
            {
                "Identifier": "h1",
                "Type": "UpdateContactEventHooks",
                "Parameters": {"EventHooks": {"CustomerQueue": connect_arn("contact-flow", FID)}},
            }
        ]
    )
    out, counts = substitute_all_arns(content, resolvers=_resolver(), strict=True)
    assert counts == {"contact_flow": 1}


def test_data_table_ids_in_flow_params():
    content = _flow(
        [{"Identifier": "d1", "Type": "EvaluateDataTable", "Parameters": {"DataTableId": DTID, "Key": "x"}}]
    )
    out, count = substitute_data_table_ids(content, resolvers=_resolver(), strict=True)
    assert count == 1
    assert out["Actions"][0]["Parameters"]["DataTableId"] == make_placeholder("data_table", "Holidays")


def test_unknown_data_table_id_strict_raises_but_unrelated_uuid_ignored():
    content = _flow(
        [
            {
                "Identifier": "d1",
                "Type": "EvaluateDataTable",
                "Parameters": {"DataTableId": "cccccccc-0000-0000-0000-000000000000"},
            }
        ]
    )
    with pytest.raises(UnresolvedResourceError):
        substitute_data_table_ids(content, resolvers=_resolver(), strict=True)
    content = _flow(
        [
            {
                "Identifier": "d1",
                "Type": "Compare",
                "Parameters": {"ComparisonValue": "cccccccc-0000-0000-0000-000000000000"},
            }
        ]
    )
    _, count = substitute_data_table_ids(content, resolvers=_resolver(), strict=True)
    assert count == 0


def test_view_template_data_table_ids():
    view = {"Template": json.dumps({"Body": {"dataTable": DTID}}), "Actions": ["Submit"]}
    out, count = substitute_view_template_data_table_ids(view, resolvers=_resolver(), strict=True)
    assert count == 1
    assert DTID not in out["Template"]


def test_extract_substituted_variables_lists_unique_placeholders():
    ph = make_placeholder("contact_flow_module", "MOD-Auth")
    found = extract_substituted_variables({"a": ph, "b": ph, "c": make_placeholder("queue", "Q")})
    assert {f["token"] for f in found} == {"contact_flow_module", "queue"}
    assert len(found) == 2
