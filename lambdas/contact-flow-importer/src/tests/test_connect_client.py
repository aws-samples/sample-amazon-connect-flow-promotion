# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_connect_client.py - Describe, version and alias calls against the real Connect API model

``botocore.stub.Stubber`` validates every request against the bundled
service model, so these tests fail on a wrong operation or parameter name
(the alias APIs name the version ``ContactFlowVersion`` for flows and
``ContactFlowModuleVersion`` for modules; CreateViewVersion takes
``VersionDescription``, the other two ``Description``).
"""

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import retry_utils  # noqa: E402
from connect_client import ConnectClient  # noqa: E402

REGION = "us-east-1"
IID = "22222222-3333-4444-5555-666666666666"
FLOW = "aaaaaaaa-0000-0000-0000-000000000001"
MODULE = "bbbbbbbb-0000-0000-0000-000000000002"
VIEW = "cccccccc-0000-0000-0000-000000000003"


@pytest.fixture
def stubbed(monkeypatch):
    monkeypatch.setattr(retry_utils.time, "sleep", lambda _s: None)
    client = boto3.client(
        "connect", region_name=REGION, aws_access_key_id="x", aws_secret_access_key="x"  # pragma: allowlist secret
    )
    with Stubber(client) as stubber:
        yield ConnectClient(IID, region=REGION, client=client), stubber
        stubber.assert_no_pending_responses()


def test_describe_module_parses_content_and_keeps_settings_verbatim(stubbed):
    connect, stubber = stubbed
    settings = '{"InputParameters": [{"Name": "pin"}]}'
    stubber.add_response(
        "describe_contact_flow_module",
        {"ContactFlowModule": {"Id": MODULE, "Content": '{"Actions": []}', "Settings": settings}},
        {"InstanceId": IID, "ContactFlowModuleId": MODULE},
    )
    module = connect.describe_module(MODULE)
    assert module["Content"] == {"Actions": []} and module["Settings"] == settings


def test_describe_view_falls_back_to_saved_for_a_never_published_view(stubbed):
    connect, stubber = stubbed
    stubber.add_client_error(
        "describe_view", "ResourceNotFoundException", expected_params={"InstanceId": IID, "ViewId": VIEW}
    )
    stubber.add_response(
        "describe_view",
        {"View": {"Id": VIEW, "Status": "SAVED", "Content": {"Template": "{}", "Actions": ["Go"]}}},
        {"InstanceId": IID, "ViewId": f"{VIEW}:$SAVED"},
    )
    assert connect.describe_view(VIEW)["Status"] == "SAVED"
    stubber.add_client_error("describe_view", "AccessDeniedException")
    with pytest.raises(ClientError):
        connect.describe_view(VIEW)


def test_create_version_for_each_type_uses_its_own_parameters(stubbed):
    connect, stubber = stubbed
    stubber.add_response(
        "create_contact_flow_version",
        {"ContactFlowArn": "arn", "Version": 4},
        {"InstanceId": IID, "ContactFlowId": FLOW, "Description": "Before promotion CHG1"},
    )
    stubber.add_response(
        "create_contact_flow_module_version",
        {"ContactFlowModuleArn": "arn", "Version": 2},
        {"InstanceId": IID, "ContactFlowModuleId": MODULE, "Description": "Before promotion CHG1"},
    )
    stubber.add_response(
        "create_view_version",
        {"View": {"Id": VIEW, "Version": 7}},
        {"InstanceId": IID, "ViewId": VIEW, "VersionDescription": "Before promotion CHG1"},
    )
    assert connect.create_version("contact_flow", FLOW, "Before promotion CHG1") == 4
    assert connect.create_version("contact_flow_module", MODULE, "Before promotion CHG1") == 2
    assert connect.create_version("view", VIEW, "Before promotion CHG1") == 7


def test_find_alias_pages_through_and_matches_by_exact_name(stubbed):
    connect, stubber = stubbed
    stubber.add_response(
        "list_contact_flow_aliases",
        {"ContactFlowAliasSummaryList": [{"AliasId": "a1", "AliasName": "PROD", "Version": 1}], "NextToken": "t"},
        {"InstanceId": IID, "ContactFlowId": FLOW, "MaxResults": 100},
    )
    stubber.add_response(
        "list_contact_flow_aliases",
        {"ContactFlowAliasSummaryList": [{"AliasId": "a2", "AliasName": "prod", "Version": 3}]},
        {"InstanceId": IID, "ContactFlowId": FLOW, "MaxResults": 100, "NextToken": "t"},
    )
    assert connect.find_alias("contact_flow", FLOW, "prod")["AliasId"] == "a2"
    stubber.add_response(
        "list_contact_flow_module_aliases",
        {"ContactFlowModuleAliasSummaryList": []},
        {"InstanceId": IID, "ContactFlowModuleId": MODULE, "MaxResults": 100},
    )
    assert connect.find_alias("contact_flow_module", MODULE, "prod") is None


def test_alias_create_update_delete_for_flows_and_modules(stubbed):
    connect, stubber = stubbed
    stubber.add_response(
        "create_contact_flow_alias",
        {"Id": "a1"},
        {"InstanceId": IID, "ContactFlowId": FLOW, "ContactFlowVersion": 4, "AliasName": "prod", "Description": "d"},
    )
    stubber.add_response(
        "update_contact_flow_alias",
        {},
        {"InstanceId": IID, "ContactFlowId": FLOW, "AliasId": "a1", "ContactFlowVersion": 3},
    )
    stubber.add_response("delete_contact_flow_alias", {}, {"InstanceId": IID, "ContactFlowId": FLOW, "AliasId": "a1"})
    stubber.add_response(
        "create_contact_flow_module_alias",
        {"Id": "m1"},
        {"InstanceId": IID, "ContactFlowModuleId": MODULE, "ContactFlowModuleVersion": 2, "AliasName": "prod"},
    )
    stubber.add_response(
        "update_contact_flow_module_alias",
        {},
        {"InstanceId": IID, "ContactFlowModuleId": MODULE, "AliasId": "m1", "ContactFlowModuleVersion": 1},
    )
    stubber.add_response(
        "delete_contact_flow_module_alias", {}, {"InstanceId": IID, "ContactFlowModuleId": MODULE, "AliasId": "m1"}
    )
    assert connect.create_alias("contact_flow", FLOW, "prod", 4, "d") == "a1"
    connect.update_alias("contact_flow", FLOW, "a1", 3)
    connect.delete_alias("contact_flow", FLOW, "a1")
    assert connect.create_alias("contact_flow_module", MODULE, "prod", 2) == "m1"
    connect.update_alias("contact_flow_module", MODULE, "m1", 1)
    connect.delete_alias("contact_flow_module", MODULE, "m1")


def test_version_calls_are_retried_on_throttling(stubbed):
    connect, stubber = stubbed
    stubber.add_client_error("create_contact_flow_version", "TooManyRequestsException")
    stubber.add_response("create_contact_flow_version", {"Version": 5})
    assert connect.create_version("contact_flow", FLOW, "") == 5
