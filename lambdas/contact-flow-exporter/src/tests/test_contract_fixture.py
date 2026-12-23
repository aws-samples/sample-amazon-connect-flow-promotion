# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_contract_fixture.py — Golden contract fixture: the Git document the exporter writes

``fixtures/contract/source_flow.json`` is a DescribeContactFlow response for a
flow in the SOURCE instance (fixed IDs and ARNs) that references a queue, a
prompt, a Lambda function named with the environment token, a flow module
(``InvokeFlowModule``), a view (``ShowView``, ARN with ``:$LATEST``), another
contact flow (``TransferToFlow``) and hours of operation. Its
``source_names`` block holds the UUID -> name maps the exporter's resolvers
return for that instance.

``fixtures/contract/expected_git_document.json`` is, byte for byte, the file
the CodeCommit and Bitbucket publishers write for that flow (template schema
v2 with ``references``). The importer's tests import it into a fake target,
so the placeholders in it are the real ones the exporter produces: this file
pins the contract between the two Lambdas, and any change to the placeholder
encoding, the substitution engine or the wrapped document shows up as a diff
to review.

The document is regenerated here through the real export path - CloudTrail
event -> handler -> Describe (mocked client) -> substitution (resolvers primed
from ``source_names``) -> S3 (moto) -> CodeCommit publisher (in-memory fake) -
and compared with the file. After a deliberate change, regenerate it with
``UPDATE_CONTRACT_FIXTURES=1`` and review the diff before committing.
"""

import copy
import hashlib
import json
import os
import re
from unittest.mock import MagicMock

import boto3
import botocore.session
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

import bitbucket_publisher
import codecommit_publisher
import connect_api_client
import connect_template
import data_table_resolver
import lambda_handler
from arn_substitution import get_registry
from conftest import REGION
from resource_resolvers import ResourceResolvers
from test_codecommit_publisher import FakeCodeCommit

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "contract")
SOURCE_PATH = os.path.join(FIXTURES, "source_flow.json")
EXPECTED_PATH = os.path.join(FIXTURES, "expected_git_document.json")
GIT_PATH = "contact-flows/Main_IVR.json"
BUCKET = "export-bucket"
UPDATE = os.environ.get("UPDATE_CONTRACT_FIXTURES", "").strip().lower() in ("1", "true", "yes")

_INSTANCE_IN_ARN = re.compile(r"instance/([0-9a-f-]{36})/")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

#: What the flow references, as (type, name) - the decoded ``references`` the document must carry.
EXPECTED_REFERENCES = {
    ("queue", "Sales"),
    ("prompt", "Welcome Message"),
    ("lambda", "dev01-customer-lookup"),
    ("contact_flow_module", "Authenticate Caller"),
    ("view", "Customer Details"),
    ("contact_flow", "After Hours"),
    ("hours_of_operation", "Business Hours"),
}


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _source():
    return _read_json(SOURCE_PATH)


def _instance_id(source):
    return _INSTANCE_IN_ARN.search(source["ContactFlow"]["Arn"]).group(1)


def _cloudtrail_event(source):
    flow = source["ContactFlow"]
    return {
        "id": "7f3c9a2e-0b1d-4e5f-8a6b-9c0d1e2f3a4b",
        "source": "aws.connect",
        "detail-type": "AWS API Call via CloudTrail",
        "time": "2026-03-02T09:15:28Z",
        "detail": {
            "eventName": "UpdateContactFlowContent",
            "eventID": "2b4d6f80-1a3c-4e5f-9b7d-0c2e4f6a8b1d",
            "eventTime": "2026-03-02T09:15:27Z",
            "userIdentity": {"arn": "arn:aws:sts::111122223333:assumed-role/ConnectAdmin/jane.doe"},
            "requestParameters": {"instanceId": _instance_id(source), "contactFlowId": flow["Id"]},
            "responseElements": {},
        },
    }


@pytest.fixture
def exported(monkeypatch):
    """Run the fixture flow through the real export path; returns the Git bytes, the S3 payload and the source."""
    source = _source()
    instance_id = _instance_id(source)
    flow = source["ContactFlow"]

    def describe_contact_flow(InstanceId, ContactFlowId):
        if (InstanceId, ContactFlowId) != (instance_id, flow["Id"]):
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "nf"}}, "Describe")
        return {"ContactFlow": copy.deepcopy(flow)}

    client = MagicMock()
    client.describe_contact_flow.side_effect = describe_contact_flow
    monkeypatch.setattr(connect_api_client, "_CONNECT_CLIENT", client)
    # The real resolver class, primed with the fixture's names; any other type lists nothing.
    resolver = ResourceResolvers(instance_id, lister=lambda *args, **kwargs: [])
    for resource_type, names in source["source_names"].items():
        resolver.prime(resource_type, names)
    data_table_resolver._set_resource_resolvers(instance_id, resolver)
    repo = FakeCodeCommit()
    monkeypatch.setattr(codecommit_publisher, "_client", repo)
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    monkeypatch.setenv("CODECOMMIT_BRANCH", "main")

    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET)
        response = lambda_handler.handler(_cloudtrail_event(source))
        assert response["statusCode"] == 200, response
        key = response["body"]["s3_key"]
        payload = json.loads(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())
    return {"git_bytes": repo.commits[-1][1][GIT_PATH], "payload": payload, "source": source}


def test_exporter_writes_exactly_the_golden_git_document(exported):
    actual = exported["git_bytes"]
    if UPDATE:
        with open(EXPECTED_PATH, "wb") as handle:
            handle.write(actual)
    with open(EXPECTED_PATH, "rb") as handle:
        expected = handle.read()
    hint = (
        "The exporter's Git document no longer matches fixtures/contract/expected_git_document.json. "
        "If the change is deliberate, rerun with UPDATE_CONTRACT_FIXTURES=1, review the diff and make sure the "
        "importer still reads the new document."
    )
    assert json.loads(actual) == json.loads(expected), hint
    assert actual == expected, hint  # byte for byte: the file IS the Git file


def test_golden_document_is_a_portable_schema_v2_template():
    with open(EXPECTED_PATH, encoding="utf-8") as handle:
        text = handle.read()
    document = json.loads(text)
    source = _source()
    assert text == json.dumps(document, indent=2, ensure_ascii=False) + "\n"  # the publishers' serialisation
    assert connect_template.schema_version_of(document) == 2 and not connect_template.is_unpublished(document)
    assert (document["resource_name"], document["resource_type"], document["type"], document["status"]) == (
        "Main IVR",
        "contact_flow",
        "CONTACT_FLOW",
        "PUBLISHED",
    )
    assert document["description"] == source["ContactFlow"]["Description"]
    assert connect_template.git_file_name(document["resource_name"]) == GIT_PATH.split("/", 1)[1]
    # Deterministic: no timestamps or audit fields (they live in the S3 payload and the commit).
    assert set(document) == {
        "schema_version",
        "resource_name",
        "resource_type",
        "type",
        "status",
        "description",
        "references",
        "content",
    }

    # Portable: nothing of the source environment is left, only placeholders.
    source_ids = {_instance_id(source), source["ContactFlow"]["Id"]}
    source_ids.update(uuid for names in source["source_names"].values() for uuid in names)
    assert not source_ids & set(_UUID.findall(text))
    assert "arn:" not in text and "111122223333" not in text

    # The references block is exactly what the content points at, with the real placeholders.
    assert {(ref["type"], ref["name"]) for ref in document["references"].values()} == EXPECTED_REFERENCES
    for placeholder, ref in document["references"].items():
        assert placeholder == connect_template.make_placeholder(ref["type"], ref["name"])
    tokens = [entry["token"] for entry in get_registry()]
    assert connect_template.build_references(document["content"], tokens) == document["references"]

    actions = {action["Identifier"]: action for action in document["content"]["Actions"]}
    view = connect_template.make_placeholder("view", "Customer Details")
    assert actions["show-details"]["Parameters"]["ViewResource"]["Id"] == f"{view}:$LATEST"
    module = connect_template.make_placeholder("contact_flow_module", "Authenticate Caller")
    assert actions["authenticate"]["Parameters"]["FlowModuleId"] == module
    lambda_arn = actions["customer-lookup"]["Parameters"]["LambdaFunctionARN"]
    assert lambda_arn == connect_template.make_placeholder("lambda", "dev01-customer-lookup")
    metadata = document["content"]["Metadata"]["ActionMetadata"]
    assert metadata["authenticate"]["parameters"]["FlowModuleId"]["id"] == module  # designer metadata too


def test_both_publishers_and_the_s3_payload_carry_the_same_document(exported):
    document = json.loads(exported["git_bytes"])
    payload = exported["payload"]
    bitbucket = bitbucket_publisher._extract_flow_content("contact_flow", payload)
    assert (json.dumps(bitbucket, indent=2, ensure_ascii=False) + "\n").encode("utf-8") == exported["git_bytes"]
    assert connect_template.document_sha256(bitbucket) == connect_template.document_sha256(document)
    assert payload["schema_version"] == 2 and payload["status"] == document["status"]
    assert payload["content"] == document["content"] and payload["references"] == document["references"]
    assert payload["changed_by"] == "arn:aws:sts::111122223333:assumed-role/ConnectAdmin/jane.doe"


def test_source_fixture_is_a_describe_contact_flow_response():
    source = _source()
    flow = source["ContactFlow"]
    shape = botocore.session.get_session().get_service_model("connect").shape_for("ContactFlow")
    assert set(flow) <= set(shape.members)
    assert flow["Type"] in shape.members["Type"].enum and flow["Status"] in shape.members["Status"].enum
    assert isinstance(flow["Content"], str)  # Connect returns Content as a JSON string
    assert flow["FlowContentSha256"] == hashlib.sha256(flow["Content"].encode("utf-8")).hexdigest()
    # Every name the resolvers know is a resource the content really references (or the flow itself).
    referenced = set(_UUID.findall(flow["Content"])) | {flow["Id"]}
    assert {uuid for names in source["source_names"].values() for uuid in names} <= referenced
    assert _instance_id(source) in flow["Content"]
