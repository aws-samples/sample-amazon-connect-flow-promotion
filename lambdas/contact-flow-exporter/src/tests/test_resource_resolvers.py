# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_resource_resolvers.py — Tests for Connect UUID -> Name lookup tables

Locks down: tables load lazily and once per instance; flow listing sends all
10 ContactFlowTypes (without ``CAMPAIGN`` etc. those flows were invisible and
strict mode failed with ``Unresolvable contact_flow UUID``); special name
fields (Username, Title, PhoneNumber); listing failures degrade to "unknown"
rather than raising; pagination follows NextToken; and Connect calls retry
throttling but not validation errors.
"""

from unittest.mock import MagicMock

from botocore.exceptions import ClientError

import connect_api_client
import data_table_resolver
from resource_resolvers import ResourceResolvers
from conftest import IID

QID = "aaaaaaaa-0000-0000-0000-000000000001"


def _lister(pages):
    calls = []

    def lister(method, key, **kwargs):
        calls.append((method, key, kwargs))
        return pages.get(method, [])

    lister.calls = calls
    return lister


def test_resolve_queue_name_and_case_insensitive():
    lister = _lister({"list_queues": [{"Id": QID.upper(), "Name": "Sales"}]})
    resolver = ResourceResolvers(IID, lister=lister)
    assert resolver.resolve("queue", QID.upper()) == "Sales"
    assert resolver.resolve("queue", QID) == "Sales"


def test_tables_are_lazy_and_cached():
    lister = _lister({"list_queues": [{"Id": QID, "Name": "Sales"}]})
    resolver = ResourceResolvers(IID, lister=lister)
    assert lister.calls == []
    resolver.resolve("queue", QID)
    resolver.resolve("queue", QID)
    assert len(lister.calls) == 1


def test_contact_flow_listing_passes_all_ten_types_including_campaign():
    lister = _lister({})
    ResourceResolvers(IID, lister=lister).resolve("contact_flow", QID)
    kwargs = lister.calls[0][2]
    assert len(kwargs["ContactFlowTypes"]) == 10
    assert "CAMPAIGN" in kwargs["ContactFlowTypes"]
    assert kwargs["InstanceId"] == IID


def test_special_name_fields():
    lister = _lister(
        {
            "list_users": [{"Id": QID, "Username": "jane"}],
            "list_evaluation_forms": [{"EvaluationFormId": QID, "Title": "QA"}],
            "list_phone_numbers_v2": [{"PhoneNumberId": QID, "PhoneNumber": "+61200000000"}],
            "list_integration_associations": [
                {
                    "IntegrationAssociationId": QID,
                    "IntegrationType": "LEX_BOT",
                    "IntegrationArn": "arn:aws:lex:r:1:bot-alias/B/A",
                }
            ],
        }
    )
    resolver = ResourceResolvers(IID, lister=lister)
    assert resolver.resolve("user", QID) == "jane"
    assert resolver.resolve("evaluation_form", QID) == "QA"
    assert resolver.resolve("phone_number", QID) == "+61200000000"
    assert resolver.resolve("integration_association", QID) == "LEX_BOT:A"


def test_list_failure_is_recorded_and_returns_none():
    def lister(method, key, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, method)

    resolver = ResourceResolvers(IID, lister=lister)
    assert resolver.resolve("prompt", QID) is None
    assert resolver.load_errors() == {"prompt": "AccessDeniedException"}


def test_prime_invalidate_and_duplicate_name_warning(caplog):
    lister = _lister(
        {"list_views": [], "list_prompts": [{"Id": "p1", "Name": "Greeting"}, {"Id": "p2", "Name": "Greeting"}]}
    )
    resolver = ResourceResolvers(IID, lister=lister)
    resolver.prime("view", {QID: "My View"})
    assert resolver.resolve("view", QID) == "My View"
    resolver.invalidate("view")
    assert resolver.resolve("view", QID) is None
    resolver.resolve("prompt", "p1")
    assert "Duplicate prompt name 'Greeting'" in caplog.text


def test_paginate_follows_next_token(monkeypatch, no_sleep):
    client = MagicMock()
    client.list_queues.side_effect = [
        {"QueueSummaryList": [{"Id": "1", "Name": "a"}], "NextToken": "t1"},
        {"QueueSummaryList": [{"Id": "2", "Name": "b"}]},
    ]
    client.list_views.side_effect = [
        {"ViewsSummaryList": [{"Id": "v1"}], "NextToken": "t"},
        {"ViewsSummaryList": [{"Id": "v2"}]},
    ]
    monkeypatch.setattr(connect_api_client, "_CONNECT_CLIENT", client)
    assert ResourceResolvers(IID).resolve("queue", "2") == "b"
    assert client.list_queues.call_args_list[1].kwargs["NextToken"] == "t1"
    views = connect_api_client._list_views_paginated_with_retry(client, IID)
    assert [v["Id"] for v in views] == ["v1", "v2"]
    assert client.list_views.call_args_list[0].kwargs["Type"] == "CUSTOMER_MANAGED"


def test_resolver_factory_caches_per_instance_with_ttl(monkeypatch):
    first = data_table_resolver._get_resource_resolvers(IID)
    assert data_table_resolver._get_resource_resolvers(IID.upper()) is first
    assert data_table_resolver._get_resource_resolvers("other") is not first
    monkeypatch.setattr(data_table_resolver, "_DEFAULT_TTL_SECONDS", 0)
    assert data_table_resolver._get_resource_resolvers(IID) is not first  # expired


def test_data_table_map_never_raises(monkeypatch):
    class Boom(ResourceResolvers):
        def get_map(self, resource_type):
            raise RuntimeError("boom")

    data_table_resolver._set_resource_resolvers(IID, Boom(IID))
    assert data_table_resolver._get_data_table_map(IID) == {}


def test_connect_calls_retry_throttling_but_not_validation(monkeypatch, no_sleep):
    throttle = ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "slow"}}, "ListQueues")
    invalid = ClientError({"Error": {"Code": "InvalidRequestException", "Message": "bad"}}, "Describe")
    client = MagicMock()
    client.list_queues.side_effect = [throttle, throttle, {"QueueSummaryList": [{"Id": "1", "Name": "a"}]}]
    client.describe_contact_flow.side_effect = invalid
    monkeypatch.setattr(connect_api_client, "_CONNECT_CLIENT", client)
    assert ResourceResolvers(IID).resolve("queue", "1") == "a"
    assert client.list_queues.call_count == 3
    try:
        connect_api_client._describe_contact_flow_with_retry(client, IID, "x")
    except ClientError:
        pass
    assert client.describe_contact_flow.call_count == 1
