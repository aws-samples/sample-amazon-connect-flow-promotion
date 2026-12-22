# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_bulk_exporter.py — Explicit, deadline-aware bulk export with continuation

Drives the handler with moto S3 and the MagicMock Connect client of
``test_lambda_handler``. Regressions locked down:

* Bulk export was only reachable through magic flow names and died at the
  Lambda timeout, leaving a half-exported type whose manifest and deletion
  mirroring then ran on an incomplete pass. ``{"action": "bulk_export"}`` now
  exports all three types (modules first); a run stops cleanly before the
  deadline, returns ``incomplete: true``, re-invokes itself with a
  continuation that resumes after the last processed resource, and runs the
  manifest and mirroring only once a type's whole inventory is done.
* The continuation payload arrives through an invoke and is validated.
"""

import json

import pytest

import bulk_exporter
import lambda_handler
from conftest import IID
from test_lambda_handler import (  # noqa: F401 - fixtures used by name
    FID,
    MID,
    TRIGGER_ID,
    _bulk_flows,
    _event,
    _objects,
    connect,
    quiet_git,
    s3,
)

EXPORTABLE = ["Campaign-Flow", "FL-Hold", "Main_Inbound_Flow"]  # export order of _bulk_flows()


class FakeContext:
    """Lambda context whose remaining time the test controls."""

    def __init__(self, remaining_ms=600_000):
        self.remaining_ms = remaining_ms
        self.aws_request_id = "req-1"

    def get_remaining_time_in_millis(self):
        return self.remaining_ms


class FakeLambda:
    def __init__(self, fail=False):
        self.invocations = []
        self.fail = fail

    def invoke(self, **kwargs):
        if self.fail:
            raise RuntimeError("lambda unavailable")
        self.invocations.append(kwargs)
        return {"StatusCode": 202}

    def payload(self, index=-1):
        return json.loads(self.invocations[index]["Payload"])


@pytest.fixture
def fake_lambda(monkeypatch):
    client = FakeLambda()
    monkeypatch.setattr(bulk_exporter, "_LAMBDA_CLIENT", client)
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "dev01-flow-exporter")
    return client


def _deadline_after(monkeypatch, context, exports):
    """Make the deadline near once ``exports`` resources have been exported."""
    real_export = bulk_exporter.export_resource
    done = []

    def export(*args, **kwargs):
        result = real_export(*args, **kwargs)
        done.append(args[3])  # the resource ID
        if len(done) >= exports:
            context.remaining_ms = 10_000
        return result

    monkeypatch.setattr(bulk_exporter, "export_resource", export)
    return done


def _action(**fields):
    return dict({"action": "bulk_export"}, **fields)


def _install_all_types(connect):
    return connect(
        flows=_bulk_flows(),
        modules={MID: {"Name": "MOD-Auth", "Content": json.dumps({"Actions": []})}},
        views={"v1": {"Name": "Profile", "Content": {"Template": "{}", "Actions": []}}},
    )


# --------------------------------------------------------------- explicit action
def test_bulk_export_action_exports_all_three_types_modules_first(s3, connect, quiet_git, monkeypatch):
    monkeypatch.setenv("CONNECT_INSTANCE_ID", IID)
    _install_all_types(connect)
    resp = lambda_handler.handler(_action(), FakeContext())
    body = resp["body"]
    assert resp["statusCode"] == 200 and body["incomplete"] is False and body["continuation"] is None
    assert list(body["results"]) == ["contact_flow_module", "view", "contact_flow"]
    assert body["exported"] == 5 and body["results"]["contact_flow"]["exported_names"] == EXPORTABLE
    assert [m[0] for m in quiet_git["mirror"]] == ["contact_flow_module", "view", "contact_flow"]
    assert not any("rd-flow-bulk" in key for key in _objects(s3))


def test_bulk_export_action_runs_only_the_requested_types(s3, connect, quiet_git):
    _install_all_types(connect)
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["view", "view"]))
    assert resp["statusCode"] == 200 and list(resp["body"]["results"]) == ["view"]
    assert resp["body"]["resource_types"] == ["view"]


@pytest.mark.parametrize(
    "request_fields,error",
    [
        ({"resource_types": ["queue"]}, "resource_types"),
        ({"resource_types": []}, "resource_types"),
        ({"resource_types": "contact_flow"}, "resource_types"),
        ({"instance_id": "not-an-instance"}, "UUID"),
        ({"instance_id": "99999999-8888-7777-6666-555555555555"}, "does not match"),
        ({"trigger_name": 5}, "trigger_name"),
        ({"continuation": {"round": 1, "resource_type": "contact_flow_module"}}, "round"),
        ({"continuation": {"round": 2, "resource_type": "view"}}, "first of resource_types"),
        ({"continuation": {"round": 2, "resource_type": "contact_flow_module", "start_after": "x"}}, "start_after"),
        ({"continuation": {"round": 2, "resource_type": "contact_flow_module", "manifest_entries": {}}}, "list"),
        ({"continuation": {"round": 999, "resource_type": "contact_flow_module"}}, "round"),
    ],
)
def test_bulk_export_action_rejects_invalid_requests(request_fields, error, monkeypatch, connect):
    client = connect(flows={})
    monkeypatch.setenv("CONNECT_INSTANCE_ID", IID)
    resp = lambda_handler.handler(_action(**request_fields))
    assert resp["statusCode"] == 400 and error in resp["body"]["error"]
    assert client.list_contact_flows.call_count == 0  # rejected before anything is listed


def test_bulk_export_needs_an_instance_and_unknown_actions_are_rejected(connect):
    connect(flows={})
    resp = lambda_handler.handler(_action())
    assert resp["statusCode"] == 400 and "CONNECT_INSTANCE_ID" in resp["body"]["error"]
    assert lambda_handler.handler({"action": "delete_everything"})["statusCode"] == 400


# --------------------------------------------------------------- deadline and continuation
def test_near_deadline_stops_cleanly_sends_continuation_and_skips_manifest_and_mirror(
    s3, connect, quiet_git, fake_lambda, monkeypatch
):
    connect(flows=_bulk_flows())
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=2)
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow", "view"]), context)
    body = resp["body"]
    flows = body["results"]["contact_flow"]
    assert resp["statusCode"] == 207 and body["incomplete"] is True and flows["incomplete"] is True
    assert flows["exported_names"] == EXPORTABLE[:2] and flows["remaining"] == 1
    assert quiet_git["manifest"] == [] and quiet_git["mirror"] == []  # nothing pruned on a partial pass
    assert flows["git"]["manifest"]["reason"] == "incomplete"
    assert body["continuation"] == {"sent": True, "round": 2}
    (invocation,) = fake_lambda.invocations
    assert (invocation["FunctionName"], invocation["InvocationType"]) == ("dev01-flow-exporter", "Event")
    payload = fake_lambda.payload()
    assert payload["action"] == "bulk_export" and payload["instance_id"] == IID
    assert payload["resource_types"] == ["contact_flow", "view"]  # the unfinished type first, then the rest
    continuation = payload["continuation"]
    assert continuation["round"] == 2 and continuation["resource_type"] == "contact_flow"
    assert continuation["start_after"]["name"] == "FL-Hold"
    assert [row["resource_name"] for row in continuation["manifest_entries"]] == EXPORTABLE[:2]


def test_continuation_resumes_after_the_cursor_and_finishes_the_type(s3, connect, quiet_git, fake_lambda, monkeypatch):
    connect(flows=_bulk_flows())
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=2)
    lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]), context)
    exported = _deadline_after(monkeypatch, FakeContext(), exports=10_000)
    resp = lambda_handler.handler(fake_lambda.payload(), FakeContext())
    body = resp["body"]
    assert resp["statusCode"] == 200 and body["incomplete"] is False and body["round"] == 2
    assert exported == [FID] and body["results"]["contact_flow"]["exported_names"] == ["Main_Inbound_Flow"]
    # The finishing round writes the manifest for the WHOLE type and mirrors against the full listing.
    assert [row["resource_name"] for row in quiet_git["manifest"][0]] == EXPORTABLE
    assert quiet_git["mirror"] == [("contact_flow", EXPORTABLE)]
    assert len(fake_lambda.invocations) == 1  # no further round


def test_deadline_between_types_continues_with_the_next_type(s3, connect, quiet_git, fake_lambda, monkeypatch):
    _install_all_types(connect)
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=1)  # the one module finishes its type, then the deadline is near
    resp = lambda_handler.handler(_action(instance_id=IID), context)
    body = resp["body"]
    assert list(body["results"]) == ["contact_flow_module"] and body["pending_types"] == ["view", "contact_flow"]
    assert quiet_git["mirror"] == [("contact_flow_module", ["MOD-Auth"])]  # the finished type was mirrored
    continuation = fake_lambda.payload()["continuation"]
    assert continuation == {"round": 2, "resource_type": "view", "start_after": None, "manifest_entries": []}


def test_magic_trigger_name_run_also_continues(s3, connect, quiet_git, fake_lambda, monkeypatch):
    connect(flows=_bulk_flows())
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=1)
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID), context)
    assert resp["statusCode"] == 207 and resp["body"]["incomplete"] is True
    assert resp["body"]["resource_type"] == "contact_flow"  # the one-type summary shape is kept
    payload = fake_lambda.payload()
    assert payload["resource_types"] == ["contact_flow"] and payload["trigger_name"] == "rd-flow-bulk-20261029"


def test_continuation_disabled_or_failing_reports_incomplete(s3, connect, quiet_git, fake_lambda, monkeypatch):
    connect(flows=_bulk_flows())
    monkeypatch.setenv("BULK_EXPORT_CONTINUATION", "false")
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=1)
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]), context)
    assert resp["body"]["incomplete"] is True and resp["body"]["continuation"]["sent"] is False
    assert fake_lambda.invocations == []
    monkeypatch.delenv("BULK_EXPORT_CONTINUATION")
    fake_lambda.fail = True
    context.remaining_ms = 300_000
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]), context)
    assert resp["body"]["continuation"] == {"sent": False, "error": "lambda unavailable"}


def test_continuation_guards_against_loops_and_oversized_payloads(fake_lambda, monkeypatch):
    payload = {
        "action": "bulk_export",
        "instance_id": IID,
        "resource_types": ["view"],
        "continuation": {"round": 2, "resource_type": "view", "start_after": None, "manifest_entries": [{"x": "y" * 50}]},
    }
    assert bulk_exporter._send_continuation(json.loads(json.dumps(payload)), progressed=False)["sent"] is False
    over = json.loads(json.dumps(payload))
    over["continuation"]["round"] = bulk_exporter._MAX_CONTINUATION_ROUNDS + 1
    assert bulk_exporter._send_continuation(over, progressed=True)["reason"] == "round limit reached"
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME")
    assert bulk_exporter._send_continuation(json.loads(json.dumps(payload)), progressed=True)["sent"] is False
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "fn")
    monkeypatch.setattr(bulk_exporter, "_MAX_CONTINUATION_BYTES", 100)
    assert bulk_exporter._send_continuation(json.loads(json.dumps(payload)), progressed=True)["sent"] is True
    assert fake_lambda.payload()["continuation"]["manifest_entries"] is None
    assert len(fake_lambda.invocations) == 1


def test_round_without_carried_rows_keeps_the_manifest_but_still_mirrors(s3, connect, quiet_git, fake_lambda):
    connect(flows=_bulk_flows())
    continuation = {
        "round": 3,
        "resource_type": "contact_flow",
        "start_after": {"name": "FL-Hold", "id": "x"},
        "manifest_entries": None,  # earlier rounds' rows were too large to carry
    }
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"], continuation=continuation))
    flows = resp["body"]["results"]["contact_flow"]
    assert flows["exported_names"] == ["Main_Inbound_Flow"]
    assert quiet_git["manifest"] == [] and flows["git"]["manifest"]["reason"] == "manifest_rows_not_carried"
    assert quiet_git["mirror"] == [("contact_flow", EXPORTABLE)]


def test_parse_continuation_keeps_only_known_manifest_fields_of_the_type():
    parsed = bulk_exporter.parse_continuation(
        {
            "round": 2,
            "resource_type": "view",
            "start_after": {"name": "A", "id": "1", "extra": "dropped"},
            "manifest_entries": [
                {"resource_type": "view", "resource_name": "A", "s3_key": "k", "evil": "dropped"},
                {"resource_type": "contact_flow", "resource_name": "other type"},
                "not a row",
            ],
        },
        ["view"],
    )
    assert parsed["start_after"] == {"name": "A", "id": "1"}
    assert parsed["manifest_entries"] == [{"resource_type": "view", "resource_name": "A", "s3_key": "k"}]


def test_every_round_makes_progress_even_when_the_deadline_is_already_near(s3, connect, quiet_git, fake_lambda):
    connect(flows=_bulk_flows())
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]), FakeContext(1_000))
    flows = resp["body"]["results"]["contact_flow"]
    assert flows["exported_names"] == EXPORTABLE[:1] and resp["body"]["continuation"]["sent"] is True
    assert fake_lambda.payload()["continuation"]["start_after"]["name"] == EXPORTABLE[0]


def test_no_context_means_no_deadline(s3, connect, quiet_git):
    connect(flows=_bulk_flows())
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]))
    assert resp["body"]["incomplete"] is False and resp["body"]["results"]["contact_flow"]["exported"] == 3


def test_bulk_export_records_status_of_unpublished_resources(s3, connect, quiet_git):
    flows = _bulk_flows()
    flows[FID]["Status"] = "SAVED"
    connect(flows=flows)
    resp = lambda_handler.handler(_action(instance_id=IID, resource_types=["contact_flow"]))
    flows_summary = resp["body"]["results"]["contact_flow"]
    assert flows_summary["unpublished"] == ["Main_Inbound_Flow"]
    rows = {row["resource_name"]: row for row in quiet_git["manifest"][0]}
    assert rows["Main_Inbound_Flow"]["status"] == "SAVED" and rows["FL-Hold"]["status"] == "PUBLISHED"
