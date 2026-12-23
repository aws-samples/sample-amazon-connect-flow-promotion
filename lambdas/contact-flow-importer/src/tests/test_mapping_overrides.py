# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_mapping_overrides.py - Overrides stay inside the target; machine-written mappings stay fresh

Regressions locked down:
* Override ARNs were only shape-checked, so a mapping copied from another
  environment could point a prod flow at a dev Lambda. An override ARN must now
  have the target's partition, Region (and instance, for Connect ARNs) and an
  account in {target} + ``ALLOWED_OVERRIDE_ACCOUNTS``.
* The importer's own source-flow-ID -> target-ARN records shared the
  ``contact_flow`` namespace with operators' overrides and were used even after
  the target flow was deleted. They now live under ``contact_flow_id`` and,
  like legacy UUID-keyed ``contact_flow`` entries, are used only while the
  target flow exists.
* The placeholder encoding existed twice; the resolver now delegates to the
  shared contract (``connect_template``).
"""

import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import connect_template  # noqa: E402
from mapping_resolver import MappingResolver, _b64_decode, _b64_encode  # noqa: E402
from test_mapping_resolver import (  # noqa: E402,F401  (fixtures are used by name)
    ACCT,
    PH,
    REGION,
    SRC_IID,
    TIID,
    _action,
    _arn,
    _env,
    _flow,
    connect,
    fake,
    resolver,
)

_FIXTURES = (_env, connect, fake, resolver)  # imported for pytest; _env is autouse
SOURCE_FLOW_ID = "abcdef01-2345-6789-abcd-ef0123456789"
STALE_ARN = _arn("contact-flow", "deadbeef-0000-0000-0000-000000000000")


def _resolve(r, token, key, action_type, param):
    content = _flow([_action("a", action_type, {param: PH(token, key)})])
    resolved, _replacements = r.resolve_arns(content)
    return resolved["Actions"][0]["Parameters"][param], r.report()


def _lambda(r, key="ghost-fn"):
    return _resolve(r, "lambda", key, "InvokeLambdaFunction", "LambdaFunctionARN")


# ============================================================================ override scope
def test_lambda_override_in_another_account_is_ignored_unless_allowed(resolver, monkeypatch, caplog):
    dev_lambda = f"arn:aws:lambda:{REGION}:999999999999:function:dev01-ghost"
    resolver._overrides = {"lambda": {"ghost-fn": dev_lambda}}
    value, report = _lambda(resolver)
    assert value == f"arn:aws:lambda:{REGION}:{ACCT}:function:ghost-fn"  # typed dummy, reported as unresolved
    assert report["dummies"] and report["overrides"] == []
    assert any("account 999999999999 is neither the target account" in w for w in report["warnings"])
    monkeypatch.setenv("ALLOWED_OVERRIDE_ACCOUNTS", " 999999999999 , not-an-account")
    value, report = _lambda(resolver)
    assert value == dev_lambda and report["overrides"][0]["value"] == dev_lambda
    assert "'not-an-account' is not a 12-digit account ID" in caplog.text


@pytest.mark.parametrize(
    "value, reason",
    [
        (f"arn:aws:lambda:eu-west-1:{ACCT}:function:x", "region eu-west-1 is not the target region"),
        (f"arn:aws-cn:lambda:{REGION}:{ACCT}:function:x", "partition aws-cn is not the target's aws"),
    ],
)
def test_override_in_another_region_or_partition_is_ignored(resolver, value, reason):
    resolver._overrides = {"lambda": {"ghost-fn": value}}
    result, report = _lambda(resolver)
    assert result != value and any(reason in w for w in report["warnings"])


def test_connect_override_must_name_the_target_instance(resolver):
    other_instance = _arn("queue", "qz", iid=SRC_IID, acct=ACCT)
    resolver._overrides = {"queue": {"Ghost": other_instance}}
    value, report = _resolve(resolver, "queue", "Ghost", "UpdateContactTargetQueue", "QueueId")
    assert value != other_instance
    assert any(f"instance {SRC_IID} is not the target instance" in w for w in report["warnings"])
    resolver._overrides = {"queue": {"Ghost": _arn("queue", "qz")}}
    assert _resolve(resolver, "queue", "Ghost", "UpdateContactTargetQueue", "QueueId")[0] == _arn("queue", "qz")


def test_global_and_aws_managed_arns_and_bare_ids_are_in_scope(resolver):
    resolver._overrides = {
        "s3_bucket": {"b": "arn:aws:s3:::prod-bucket"},
        "view": {"My View": f"arn:aws:connect:{REGION}:aws:view/standard-form"},
    }
    assert resolver._resolve_override("s3_bucket", "b") == "arn:aws:s3:::prod-bucket"
    assert resolver._resolve_override("view", "My View") == f"arn:aws:connect:{REGION}:aws:view/standard-form"
    assert resolver._override_out_of_scope("contact_flow_module", "11111111-2222-3333-4444-555555555555") is None
    assert resolver._override_out_of_scope("queue", "Support") is None
    assert resolver._override_out_of_scope("lambda", "arn:aws:lambda") == "not a complete ARN"
    gov = MappingResolver(resolver.connect, target_env="test01", region="us-gov-west-1", account_id=ACCT)
    assert gov._target_partition() == "aws-us-gov"


def test_raw_data_table_id_override_arn_from_another_account_is_ignored(resolver):
    raw = "eeeeeeee-0000-0000-0000-0000000000ff"
    foreign = f"arn:aws:connect:{REGION}:999999999999:instance/{TIID}/data-table/{raw}"
    resolver._overrides = {"data_table": {raw: foreign}}
    assert resolver._replace_one_data_table_uuid(raw, {}) == (raw, False)
    assert any("override ignored: account 999999999999" in w for w in resolver._report["warnings"])
    resolver._overrides = {"data_table": {raw: "dddddddd-0000-0000-0000-00000000000a"}}
    assert resolver._replace_one_data_table_uuid(raw, {}) == ("dddddddd-0000-0000-0000-00000000000a", True)


# ============================================================================ machine-written flow mappings
def _transfer(r, key):
    return _resolve(r, "contact_flow", key, "TransferToFlow", "ContactFlowId")


def test_recorded_flow_mapping_is_used_only_while_the_target_flow_exists(resolver, fake):
    live = fake.add_flow("Live")
    resolver._overrides = {"contact_flow_id": {SOURCE_FLOW_ID: STALE_ARN}}
    value, report = _transfer(resolver, SOURCE_FLOW_ID)
    assert value.endswith("/contact-flow/00000000-0000-0000-0000-000000000000")  # stale -> unresolved dummy
    assert any("contact_flow_id mapping for source flow" in w and "stale" in w for w in report["warnings"])
    resolver._overrides = {"contact_flow_id": {SOURCE_FLOW_ID: live["Arn"]}}
    value, report = _transfer(resolver, SOURCE_FLOW_ID)
    assert value == live["Arn"] and report["overrides"][0]["via"] == "recorded"


def test_legacy_uuid_keyed_flow_entries_get_the_same_live_check(resolver, fake):
    live = fake.add_flow("Live")
    resolver._overrides = {"contact_flow": {SOURCE_FLOW_ID: STALE_ARN}}
    value, report = _transfer(resolver, SOURCE_FLOW_ID)
    assert value != STALE_ARN and any("stale" in w for w in report["warnings"])
    resolver._overrides = {"contact_flow": {SOURCE_FLOW_ID: live["Arn"]}}
    assert _transfer(resolver, SOURCE_FLOW_ID)[0] == live["Arn"]
    # Operators' name-keyed flow overrides keep working as before.
    resolver._overrides = {"contact_flow": {"Renamed": live["Arn"]}}
    assert _transfer(resolver, "Renamed")[0] == live["Arn"]


def test_write_flow_mapping_uses_its_own_namespace_and_skips_identical_records(connect, monkeypatch):
    monkeypatch.setenv("MAPPING_STORAGE", "parameter_store")
    target_arn = _arn("contact-flow", "f1")
    with mock_aws():
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r.write_flow_mapping(SOURCE_FLOW_ID, target_arn)
        name = f"/connect-flow-promotion/test01/flow-mappings/contact_flow_id/{SOURCE_FLOW_ID}"
        ssm = boto3.client("ssm", region_name=REGION)
        assert ssm.get_parameter(Name=name)["Parameter"]["Value"] == target_arn
        writes = []
        monkeypatch.setattr(r, "_write_to_parameter_store", lambda *a: writes.append(a))
        assert r.write_flow_mapping(SOURCE_FLOW_ID, target_arn) and writes == []
        assert r.write_flow_mapping(SOURCE_FLOW_ID, _arn("contact-flow", "f2")) and len(writes) == 1


def test_mapping_loader_accepts_the_machine_namespace(connect, monkeypatch, caplog):
    monkeypatch.setenv("MAPPING_STORAGE", "s3")
    monkeypatch.setenv("MAPPING_S3_BUCKET", "mappings")
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket="mappings")
        s3.put_object(
            Bucket="mappings",
            Key="connect-flow-promotion/flow-mappings/test01.json",
            Body=json.dumps({"contact_flow_id": {SOURCE_FLOW_ID: _arn("contact-flow", "f1")}}),
        )
        r = MappingResolver(connect, target_env="test01", account_id=ACCT)
        assert r.get_override("contact_flow_id", SOURCE_FLOW_ID) == _arn("contact-flow", "f1")
        assert "unknown placeholder type" not in caplog.text


# ============================================================================ shared encoding
def test_placeholder_helpers_delegate_to_the_shared_contract():
    for value in ("Sales", "BOT1234567/ALIAS12345", "Queue + West/1?"):
        assert _b64_encode(value) == connect_template.encode_key(value)
        assert _b64_decode(_b64_encode(value)) == value
    assert MappingResolver.make_placeholder("queue", "Sales") == connect_template.make_placeholder("queue", "Sales")
    assert _b64_decode("%%%") is None and connect_template.decode_key("%%%") is None
