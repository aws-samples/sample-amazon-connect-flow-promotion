# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Tests for the shared template contract and the EMF helper."""

import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import connect_template as ct  # noqa: E402
import emf_metrics  # noqa: E402


@pytest.mark.parametrize("name", ["Sales", "Main IVR", "a/b c", "Ünïcødé ✓", "x" * 300, "module_x"])
def test_encode_decode_round_trip_and_safe_alphabet(name):
    encoded = ct.encode_key(name)
    assert ct.decode_key(encoded) == name
    assert all(ch.isalnum() or ch == "_" for ch in encoded)


def test_decode_tolerates_missing_padding_and_rejects_garbage():
    assert ct.decode_key(ct.encode_key("ab").replace("_eq_", "")) == "ab"
    assert ct.decode_key("!!!") is None
    assert ct.decode_key("") is None
    assert ct.decode_key(None) is None


def test_placeholder_pattern_prefers_longest_token():
    module = ct.make_placeholder("contact_flow_module", "Greeting")
    flow = ct.make_placeholder("contact_flow", "Main IVR")
    found = ct.find_placeholders({"a": module, "b": [flow, flow]}, ct.PROMOTABLE_TYPES)
    assert {(t, n) for _, t, n in found} == {("contact_flow_module", "Greeting"), ("contact_flow", "Main IVR")}
    assert len(found) == 2
    assert ct.PROMOTABLE_PLACEHOLDER.fullmatch(module).group(1) == "contact_flow_module"


def test_build_references_is_sorted_and_decoded():
    content = {"x": ct.make_placeholder("queue", "Sales"), "y": ct.make_placeholder("lambda", "dev01-lookup")}
    refs = ct.build_references(content, ["queue", "lambda"])
    assert list(refs) == sorted(refs)
    assert {v["name"] for v in refs.values()} == {"Sales", "dev01-lookup"}
    assert ct.build_references({"x": "${not_ours}"}, ["queue"]) == {}


def test_naming_rules_agree():
    assert ct.git_file_name("Main IVR/v2") == "Main_IVR-v2.json"
    assert ct.s3_key_stem("Main IVR (v2)") == "Main_IVR__v2_"
    # A display name, the Git stem and the S3 stem compare equal.
    assert ct.name_match_key("Main IVR (v2)") == ct.name_match_key("Main_IVR_(v2)") == ct.name_match_key("main_ivr__v2_")


def test_document_sha256_ignores_key_order():
    assert ct.document_sha256({"a": 1, "b": [1, 2]}) == ct.document_sha256({"b": [1, 2], "a": 1})
    assert ct.document_sha256({"a": 1}) != ct.document_sha256({"a": 2})


def test_schema_version_rules():
    assert ct.schema_version_of({}) == 1
    assert ct.schema_version_of({"schema_version": 2}) == 2
    with pytest.raises(ct.UnsupportedSchemaVersion):
        ct.schema_version_of({"schema_version": 99})
    with pytest.raises(ct.UnsupportedSchemaVersion):
        ct.schema_version_of({"schema_version": "x"})


def test_is_unpublished():
    assert ct.is_unpublished({"status": "SAVED"})
    assert not ct.is_unpublished({"status": "PUBLISHED"})
    assert not ct.is_unpublished({})


def test_emf_record_shape(monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
    out = io.StringIO()
    line = emf_metrics.emit({"ResourcesImported": 2, "ResourcesFailed": 0, "Skip": None}, stream=out)
    record = json.loads(line)
    assert record["Function"] == "fn" and record["ResourcesImported"] == 2.0 and "Skip" not in record
    spec = record["_aws"]["CloudWatchMetrics"][0]
    assert spec["Namespace"] == "ConnectFlowPromotion" and spec["Dimensions"] == [["Function"]]
    assert emf_metrics.emit({}) is None
