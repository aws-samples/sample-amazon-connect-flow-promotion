# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_event_router.py — Regression tests for CloudTrail ID normalisation and routing

Locks down the September 2026 incident where relayed EventBridge events
carried a double-encoded qualified ID (``<uuid>%253A%2524SAVED``) and a full
module ARN; the router returned the qualified string / the INSTANCE uuid and
DescribeContactFlowModule failed with::

    InvalidRequestException: Invalid ContactFlowModuleId

Also covers resource-type detection order (``contactflowmodule`` before
``contactflow``), the three separate bulk-trigger detectors and the deletion
mirroring guards.
"""

import pytest

import event_router
from event_router import (
    _extract_view_id,
    _is_bulk_trigger,
    _is_export_excluded,
    _is_module_bulk_trigger,
    _is_view_bulk_trigger,
    _maybe_mirror_deletions,
    determine_resource_type,
    extract_resource_ids,
    normalize_resource_id,
)
from conftest import IID

RID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_determine_resource_type():
    cases = {
        "UpdateContactFlowModuleContent": ("contact_flow_module", "contact-flow-modules"),
        "CreateContactFlowModule": ("contact_flow_module", "contact-flow-modules"),
        "UpdateViewContent": ("view", "views"),
        "CreateView": ("view", "views"),
        "UpdateContactFlowContent": ("contact_flow", "contact-flows"),
        "PublishFlowVersion": ("contact_flow", "contact-flows"),
        "CreateRule": ("rule", "rules"),
        "UpdateEvaluationForm": ("evaluation_form", "evaluation-forms"),
        "SomethingElse": ("contact_flow", "contact-flows"),
    }
    for event_name, expected in cases.items():
        assert determine_resource_type(event_name) == expected, event_name


@pytest.mark.parametrize(
    "raw",
    [
        f"{RID}%253A%2524SAVED",  # double-encoded :$SAVED (the incident)
        f"{RID}:$LATEST",
        # full ARN: the RESOURCE uuid must win, not the instance uuid
        f"arn:aws:connect:us-east-1:1:instance/{IID}/flow-module/{RID}",
        f"arn%3Aaws%3Aconnect%3Aus-east-1%3A1%3Ainstance%2F{IID}%2Fview%2F{RID}",
    ],
)
def test_normalize_resource_id_returns_bare_resource_uuid(raw):
    assert normalize_resource_id(raw) == RID


def test_normalize_other_shapes():
    for raw in (
        RID,
        f"{RID}%3A%24SAVED",
        f"{RID}:7",
        f"arn:aws:connect:us-east-1:123456789012:instance/{IID}/contact-flow/{RID}:$SAVED",
    ):
        assert normalize_resource_id(raw) == RID, raw
    assert normalize_resource_id("not-a-uuid:$SAVED") == "not-a-uuid"
    assert normalize_resource_id(None) is None


def test_extract_resource_ids_from_request_and_from_arn():
    detail = {"requestParameters": {"instanceId": IID, "contactFlowId": f"{RID}%3A%24SAVED"}}
    assert extract_resource_ids(detail, "contact_flow") == (IID, RID)
    arn = f"arn:aws:connect:us-east-1:123456789012:instance/{IID}/flow-module/{RID}"
    detail = {"requestParameters": {}, "responseElements": {"arn": arn, "id": RID}}
    assert extract_resource_ids(detail, "contact_flow_module") == (IID, RID)


def test_extract_view_id_from_nested_create_view_response():
    arn = f"arn:aws:connect:us-east-1:123456789012:instance/{IID}/view/{RID}"
    assert _extract_view_id({}, {"view": {"id": RID, "arn": arn}}) == RID
    detail = {"requestParameters": {"instanceId": IID}, "responseElements": {"view": {"arn": arn}}}
    assert extract_resource_ids(detail, "view") == (IID, RID)


def test_three_separate_bulk_trigger_detectors():
    assert _is_bulk_trigger("RD-FLOW-BULK-20261029") and not _is_bulk_trigger("rd-module-bulk")
    assert _is_module_bulk_trigger("rd-module-bulk") and not _is_module_bulk_trigger("rd-flow-bulk")
    assert _is_view_bulk_trigger("rd-view-bulk-x") and not _is_view_bulk_trigger("Main_Inbound_Flow")
    for name in ("rd-flow-bulk", "rd-module-bulk-1", "RD-VIEW-BULK"):
        assert _is_export_excluded(name), name
    for name in ("Main_Inbound_Flow", "", "flow-rd-flow-bulk"):
        assert not _is_export_excluded(name), name


def test_bulk_trigger_names_overridable(monkeypatch):
    monkeypatch.setenv("BULK_EXPORT_TRIGGER_NAME", "export-everything")
    assert _is_bulk_trigger("Export-Everything-now")
    assert not _is_bulk_trigger("rd-flow-bulk")
    assert _is_export_excluded("export-everything")


def test_mirror_deletions_guards(monkeypatch):
    calls = []
    import bitbucket_publisher

    monkeypatch.setattr(
        bitbucket_publisher,
        "delete_stale_from_bitbucket",
        lambda *a: calls.append(a) or {"success": True, "deleted": []},
    )
    _maybe_mirror_deletions("contact_flow", [], "dev01", IID, "T")  # empty list refused
    monkeypatch.setenv("MIRROR_DELETIONS", "false")
    _maybe_mirror_deletions("contact_flow", ["A"], "dev01", IID, "T")  # disabled
    assert calls == []
    monkeypatch.setenv("MIRROR_DELETIONS", "true")
    _maybe_mirror_deletions("releases", ["V"], "dev01", IID, "T")  # not an exported type: refused
    _maybe_mirror_deletions("view", ["V"], "dev01", IID, "T")
    assert calls == [("view", ["V"], "dev01", IID, "T")]
    assert event_router._maybe_dispatch_bulk_export("Main_Inbound_Flow", IID, "E") is None
