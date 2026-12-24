# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
test_contract.py - The exporter -> promote.py -> importer contract, end to end.

The exporter's golden Git document
(``contact-flow-exporter/src/tests/fixtures/contract/expected_git_document.json``, regenerated
by the exporter's own contract test) is promoted with the REAL ``infra/scripts/promote.py``
plan and apply functions into the REAL importer handler: S3 is moto, Connect is the in-memory
``FakeConnect``, and the Lambda invoke calls ``lambda_handler.handler`` in-process. A change to
the template schema, the placeholder encoding, the importer request or its response that one
side makes without the other fails here.
"""

import importlib.util
import io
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
import lambda_handler  # noqa: E402
import sns_notifier  # noqa: E402
from test_mapping_resolver import ACCT, REGION, TIID, FakeConnect, _arn, _env  # noqa: E402,F401  (_env: autouse)

_AUTOUSE_FIXTURES = (_env,)  # imported for its autouse side effect (baseline env per test)

REPO_ROOT = os.path.abspath(os.path.join(SRC, "..", "..", ".."))
GOLDEN = os.path.join(
    REPO_ROOT, "lambdas", "contact-flow-exporter", "src", "tests", "fixtures", "contract", "expected_git_document.json"
)
PROMOTE = os.path.join(REPO_ROOT, "infra", "scripts", "promote.py")
BUCKET = "test01-imports"
MAIN = ("contact_flow", "Main IVR")


def _load_promote():
    spec = importlib.util.spec_from_file_location("promote_under_test", PROMOTE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _InProcessLambda:
    """``lambda.invoke`` that runs the importer handler in this process (what Lambda would do)."""

    def __init__(self) -> None:
        self.payloads = []

    def invoke(self, FunctionName, Payload, **_kw):  # noqa: N803 - boto3 parameter names
        request = json.loads(Payload)
        self.payloads.append(request)
        result = lambda_handler.handler(request, None)
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(result, default=str).encode("utf-8"))}


class _Target:
    """promote.Target stand-in: the target account's S3 (moto) and the in-process importer."""

    def __init__(self, s3) -> None:
        self.s3, self.lam = s3, _InProcessLambda()

    def client(self, service, **_kw):
        return {"s3": self.s3, "lambda": self.lam}[service]


def _seed_target(fake: FakeConnect, with_queue: bool = True) -> None:
    """Target environment resources named as the template references them (Lambda env token swapped)."""
    queues = [{"Name": "Sales", "Id": "q-sales", "Arn": _arn("queue", "q-sales")}] if with_queue else []
    fake.add_list("list_queues", "QueueSummaryList", queues)
    fake.add_list(
        "list_prompts", "PromptSummaryList", [{"Name": "Welcome Message", "Id": "p1", "Arn": _arn("prompt", "p1")}]
    )
    fake.add_list(
        "list_hours_of_operations",
        "HoursOfOperationSummaryList",
        [{"Name": "Business Hours", "Id": "h1", "Arn": _arn("operating-hours", "h1")}],
    )
    fake.add_list("lambda", "LambdaFunctions", [f"arn:aws:lambda:{REGION}:{ACCT}:function:test01-customer-lookup"])
    fake.add_module("Authenticate Caller")
    fake.add_view("Customer Details")
    fake.add_flow("After Hours")


@pytest.fixture
def golden():
    with open(GOLDEN, encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture
def promotion(monkeypatch, tmp_path, golden):
    """A checkout holding the golden document, promote.py wired to moto S3 and the in-process importer."""
    folder = tmp_path / connect_template.FOLDERS["contact_flow"]
    folder.mkdir()
    (folder / connect_template.git_file_name(golden["resource_name"])).write_text(json.dumps(golden), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    for name, value in {
        "S3_BUCKET": BUCKET,
        "ARCHIVE_AFTER_IMPORT": "true",
        "IMPORT_BUCKET": BUCKET,
        "IMPORTER_FUNCTION": "test01-flow-importer",
        "TARGET_ENV": "test01",
        "PIPELINE_EXECUTION_ID": "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(lambda_handler, "_S3_WRAPPER", None)
    monkeypatch.setattr(sns_notifier, "_SNS_CLIENT", None)
    fake = FakeConnect()
    monkeypatch.setattr(lambda_handler, "_BOTO_CONNECT", fake)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        promote = _load_promote()
        yield promote, _Target(s3), fake, s3


def test_golden_document_is_a_schema_v2_template(golden):
    assert connect_template.schema_version_of(golden) == connect_template.SCHEMA_VERSION
    assert not connect_template.is_unpublished(golden)
    tokens = {ref["type"] for ref in golden["references"].values()}
    assert golden["references"] == connect_template.build_references(golden["content"], tokens)


def test_plan_then_apply_resolves_every_reference_to_the_target(promotion, golden, capsys):
    promote, target, fake, s3 = promotion
    _seed_target(fake)
    index = promote.load_repo()
    assert MAIN in index

    promote.run_plan(target, index, [MAIN], "CHG-CONTRACT", "Main IVR", "dev01", "connect-exports")
    plan_request = target.lam.payloads[-1]
    assert plan_request["mode"] == "plan" and plan_request["keys"][0].startswith("plans/")
    out = capsys.readouterr().out
    assert "Plan is clean." in out and "create" in out
    assert not [f for f in fake.flows.values() if f["Name"] == "Main IVR"]  # the plan wrote nothing

    promote.run_apply(target, index, [MAIN], "CHG-CONTRACT", "dev01", "connect-exports", True)
    apply_request = target.lam.payloads[-1]
    assert apply_request["mode"] == "apply" and apply_request["rollback_on_failure"] is True
    flow = fake.flow_named("Main IVR")
    text = flow["Content"]
    # No placeholder of the template survives, and every reference points at a TARGET resource.
    assert not [p for p in golden["references"] if p in text]
    for expected in (
        _arn("queue", "q-sales"),
        _arn("prompt", "p1"),
        _arn("operating-hours", "h1"),
        f"arn:aws:lambda:{REGION}:{ACCT}:function:test01-customer-lookup",
        fake.flow_named("After Hours")["Arn"],
        next(v["Arn"] for v in fake.views.values() if v["Name"] == "Customer Details"),
        next(m["Id"] for m in fake.modules.values() if m["Name"] == "Authenticate Caller"),
    ):
        assert expected in text, expected
    assert "dev01-customer-lookup" not in text and TIID in flow["Arn"]
    out = capsys.readouterr().out
    assert "Main IVR: created" in out

    # Re-promoting the same template changes nothing and still succeeds.
    promote.run_apply(target, index, [MAIN], "CHG-CONTRACT", "dev01", "connect-exports", True)
    assert "Main IVR: unchanged" in capsys.readouterr().out


def test_plan_with_a_missing_target_resource_fails_before_anything_is_written(promotion):
    promote, target, fake, _s3 = promotion
    _seed_target(fake, with_queue=False)
    index = promote.load_repo()
    with pytest.raises(SystemExit) as stopped:
        promote.run_plan(target, index, [MAIN], "CHG-CONTRACT", "Main IVR", "dev01", "connect-exports")
    assert "the plan is not clean" in str(stopped.value)
    assert not [f for f in fake.flows.values() if f["Name"] == "Main IVR"]
