# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_lambda_handler.py — Handler tests: trigger detection, client init, routing

End-to-end through ``handler`` with moto S3 and ``FakeConnect``.

Regressions locked down:
* ``_setup_proxy_environment`` must EXTEND ``NO_PROXY`` - an early version
  overwrote it and broke routes the deployment layer had tuned (a caller's
  ``corp.local`` entry disappeared) - and must run before boto3 is imported.
* ``_initialize_clients`` wires the ``flow_importer`` globals with a FRESH
  resolver per invocation (a cached Name -> ARN map resolved to deleted flows).
* A batch is multi-pass: two flows that reference each other both import.
* Failed documents stay in place for the next run; imported ones are archived.
* Archiving moved only the imported key, so three runs over three saves
  applied 11:00, then 10:00, then 09:00. Older versions now leave the prefix
  with the imported one.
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

import flow_importer  # noqa: E402
import lambda_handler  # noqa: E402
import sns_notifier  # noqa: E402
from mapping_resolver import MappingResolver  # noqa: E402
from test_mapping_resolver import REGION, SRC_IID, FakeConnect, _env  # noqa: E402,F401  (_env: autouse)

_AUTOUSE_FIXTURES = (_env,)  # imported for its autouse side effect (baseline env per test)

BUCKET = "export-bucket"
PH = MappingResolver.make_placeholder


def _payload(name, flow_type="CONTACT_FLOW", target=None, ts="20261029T031834Z"):
    """Exporter S3 payload shape."""
    actions = [{"Identifier": "a1", "Type": "DisconnectParticipant", "Parameters": {}, "Transitions": {}}]
    if target:
        actions.insert(
            0,
            {
                "Identifier": "a0",
                "Type": "TransferToFlow",
                "Parameters": {"ContactFlowId": PH("contact_flow", target)},
                "Transitions": {"NextAction": "a1"},
            },
        )
    return {
        "event_name": "UpdateContactFlowContent",
        "resource_type": "contact_flow",
        "resource_name": name,
        "exported_at": ts,
        "contact_flow_type": flow_type,
        "description": "",
        "content": {"Version": "2019-10-30", "StartAction": actions[0]["Identifier"], "Actions": actions},
    }


def _key(name, ts="20261029T031834Z"):
    return f"connect-exports/contact-flows/dev01/{SRC_IID}/{name}_{ts}.json"


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("S3_BUCKET", BUCKET)
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    monkeypatch.setattr(lambda_handler, "_S3_WRAPPER", None)
    monkeypatch.setattr(sns_notifier, "_SNS_CLIENT", None)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        yield s3


@pytest.fixture
def fake(monkeypatch):
    f = FakeConnect()
    monkeypatch.setattr(lambda_handler, "_BOTO_CONNECT", f)
    return f


def _put(s3, key, body):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body) if not isinstance(body, str) else body)


def _s3_event(key):
    return {"Records": [{"eventSource": "aws:s3", "s3": {"bucket": {"name": BUCKET}, "object": {"key": key}}}]}


def _keys(s3):
    return sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []))


# --------------------------------------------------------------------------- routing / init
def test_detect_trigger_and_missing_env(monkeypatch):
    assert lambda_handler._detect_trigger(_s3_event("k")) == "s3"
    assert lambda_handler._detect_trigger({"action": "batch_import"}) == "batch"
    assert lambda_handler._detect_trigger({"flow_names": ["A"]}) == "api"
    assert lambda_handler._detect_trigger({}) == "api" and lambda_handler._detect_trigger([]) == "api"
    monkeypatch.delenv("TARGET_INSTANCE_ID")
    response = lambda_handler.handler({})
    assert response["statusCode"] == 500 and response["body"]["missing"] == ["TARGET_INSTANCE_ID"]


def test_proxy_setup_extends_no_proxy_and_runs_before_boto3(monkeypatch):
    source = open(lambda_handler.__file__, encoding="utf-8").read()
    setup_call = source.index("\n_setup_proxy_environment()\n")
    first_import = min(
        source.index(m) for m in ("import flow_importer", "from connect_client", "import boto3") if m in source
    )
    assert setup_call < first_import
    for var in ("https_proxy", "HTTP_PROXY", "http_proxy", "no_proxy"):  # restored after the test
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("NO_PROXY", "corp.local")
    lambda_handler._setup_proxy_environment()
    no_proxy = os.environ["NO_PROXY"].split(",")
    assert no_proxy[0] == "corp.local"  # caller entry preserved (extend, not overwrite)
    assert {
        "169.254.169.254",
        "169.254.170.2",
        "localhost",
        "127.0.0.1",
        ".corp.example.com",
        f"ssm.{REGION}.amazonaws.com",
        f".dynamodb.{REGION}.amazonaws.com",
        f".secretsmanager.{REGION}.amazonaws.com",
    } <= set(no_proxy)
    assert os.environ["HTTP_PROXY"] == "http://proxy:3128" and os.environ["no_proxy"] == os.environ["NO_PROXY"]


def test_proxy_left_as_is_when_vpc_endpoints_present(monkeypatch, caplog):
    monkeypatch.setenv("no_proxy", "")
    tuned = f"corp.local,s3.{REGION}.amazonaws.com"
    monkeypatch.setenv("NO_PROXY", tuned)
    lambda_handler._setup_proxy_environment()
    assert os.environ["NO_PROXY"] == tuned and os.environ["no_proxy"] == tuned
    assert "VPC endpoints in use" in caplog.text


def test_initialize_clients_wires_globals_with_fresh_resolver(aws, fake):
    lambda_handler._initialize_clients()
    first = flow_importer._RESOLVER
    assert flow_importer._CONNECT_CLIENT.client is fake and flow_importer._S3_CLIENT is lambda_handler._S3_WRAPPER
    assert first.target_env == "test01" and first.source_env == "dev01"
    lambda_handler._initialize_clients()
    assert flow_importer._RESOLVER is not first  # per-invocation caches
    assert lambda_handler._BOTO_CONNECT is fake  # boto client reused across invocations


# --------------------------------------------------------------------------- triggers
def test_s3_event_imports_and_archives(aws, fake):
    _put(aws, _key("FL-Hold"), _payload("FL-Hold", "AGENT_HOLD"))
    response = lambda_handler.handler(_s3_event(_key("FL-Hold")))
    assert response["statusCode"] == 200 and response["body"]["imported"] == 1
    assert next(iter(fake.flows.values()))["ContactFlowType"] == "AGENT_HOLD"
    assert all(k.startswith("archive/imported/") for k in _keys(aws))
    # A flow referencing an exported-but-not-imported flow falls back to a batch import.
    _put(aws, _key("A"), _payload("A", target="B"))
    _put(aws, _key("B"), _payload("B"))
    response = lambda_handler.handler(_s3_event(_key("A")))
    body = response["body"]
    assert response["statusCode"] == 200 and body["fallback_from"] == _key("A") and body["imported"] == 2
    by_name = {f["Name"]: f for f in fake.flows.values()}
    assert json.loads(by_name["A"]["Content"])["Actions"][0]["Parameters"]["ContactFlowId"] == by_name["B"]["Arn"]


def test_batch_import_is_multi_pass_latest_version_only(aws, fake):
    _put(aws, _key("A", "20261001T000000Z"), _payload("A", target="Old"))
    _put(aws, _key("A", "20261029T000000Z"), _payload("A", target="B"))
    _put(aws, _key("B"), _payload("B", target="A"))
    response = lambda_handler.handler({"action": "batch_import", "source_env": "dev01"})
    body = response["body"]
    assert response["statusCode"] == 200 and body["imported"] == 2 and body["passes"] == 1
    assert body["cycles"] == [["contact_flow:A", "contact_flow:B"]]
    by_name = {f["Name"]: f for f in fake.flows.values()}
    assert json.loads(by_name["A"]["Content"])["Actions"][0]["Parameters"]["ContactFlowId"] == by_name["B"]["Arn"]
    # The superseded version is never imported, and leaves the prefix with the version that was.
    assert body["archived"] == 2 and body["archived_superseded"] == 1
    assert any(k.endswith(_key("A", "20261001T000000Z")) and "/superseded/" in k for k in _keys(aws))
    assert not any(k.startswith("connect-exports/") for k in _keys(aws))


def _marked_payload(name, marker):
    """Flow payload whose single action identifier tells which save it came from."""
    payload = _payload(name)
    payload["content"]["Actions"][0]["Identifier"] = marker
    payload["content"]["StartAction"] = marker
    return payload


def test_repeated_imports_never_walk_back_through_history(aws, fake):
    """Three saves, three runs: every run leaves the newest content; older saves are never re-applied."""
    for hour in ("09", "10", "11"):
        _put(aws, _key("A", f"20261029T{hour}0000Z"), _marked_payload("A", f"save-{hour}"))
    markers = []
    for _ in range(3):
        lambda_handler.handler({"action": "batch_import", "source_env": "dev01"})
        markers.append(json.loads(fake.flow_named("A")["Content"])["StartAction"])
    assert markers == ["save-11", "save-11", "save-11"]
    assert all(k.startswith("archive/") for k in _keys(aws))


def test_batch_partial_failure_returns_207_and_notifies(aws, fake, monkeypatch):
    monkeypatch.setenv("SNS_NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:210987654321:imports")
    published = []
    monkeypatch.setattr(
        sns_notifier, "_SNS_CLIENT", type("C", (), {"publish": lambda self, **kw: published.append(kw)})()
    )
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    _put(aws, _key("Bad"), _payload("Bad"))
    _put(aws, _key("Good"), _payload("Good"))
    response = lambda_handler.handler({"action": "batch_import", "max_flows": 10, "max_passes": 2})
    assert response["statusCode"] == 207
    assert (response["body"]["imported"], response["body"]["failed"]) == (1, 1)
    assert "PARTIAL" in published[0]["Subject"]
    assert _key("Bad") in _keys(aws)  # failed object stays in place for the next run
    assert lambda_handler.handler({"action": "batch_import", "max_flows": "x"})["statusCode"] == 400


def test_api_import_named_flows_reports_missing(aws, fake):
    _put(aws, _key("A"), _payload("A"))
    _put(aws, _key("B"), _payload("B"))
    response = lambda_handler.handler({"source_env": "dev01", "flow_names": ["A", "Nope"], "change_id": "CHG0012345"})
    body = response["body"]
    assert response["statusCode"] == 207 and body["change_id"] == "CHG0012345"
    assert {r["resource_name"]: r["status"] for r in body["results"]} == {"A": "updated", "Nope": "skipped"}


def test_api_gateway_body_validation(aws, fake):
    _put(aws, _key("A"), _payload("A"))
    ok = lambda_handler.handler({"body": json.dumps({"flow_names": ["A"]})})
    assert ok["statusCode"] == 200 and ok["body"]["imported"] == 1
    assert lambda_handler.handler({"flow_names": []})["statusCode"] == 400
    assert lambda_handler.handler({"body": "{bad"})["statusCode"] == 400
    assert lambda_handler.handler({"flow_names": ["Nope"]})["statusCode"] == 404


def test_batch_and_api_imports_need_a_configured_bucket(aws, fake, monkeypatch):
    """No predictable fallback bucket name: without S3_BUCKET (or a bucket in the event) nothing is read."""
    monkeypatch.delenv("S3_BUCKET", raising=False)
    batch = lambda_handler.handler({"action": "batch_import", "source_env": "dev01"})
    assert batch["statusCode"] == 500 and "S3_BUCKET" in batch["body"]["error"]
    api = lambda_handler.handler({"source_env": "dev01", "flow_names": ["A"]})
    assert api["statusCode"] == 500 and "S3_BUCKET" in api["body"]["error"]
