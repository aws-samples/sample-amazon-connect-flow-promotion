# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_export_metrics.py — The exporter's EMF metrics, read from stdout

Drives the handler with moto S3 and the MagicMock Connect client of
``test_lambda_handler`` and parses the EMF line ``emf_metrics`` prints.
Regressions locked down:

* The source stack alarms on ``ExportFailures``, ``GitPublishFailures`` and
  ``BulkExportIncomplete``, but nothing emitted them, so a failed export or
  Git push was visible only in logs. Every invocation now prints exactly one
  EMF line, also when the export raises.
* An incomplete bulk run that scheduled its continuation is routine on large
  instances and must not alarm; only an incomplete run WITHOUT a
  continuation counts.
* Metrics can never fail, or replace the exception of, an export.
"""

import json

import pytest
from botocore.exceptions import ClientError

import emf_metrics
import flow_exporter
import lambda_handler
from arn_substitution import UnresolvedResourceError
from conftest import IID, connect_arn
from test_bulk_exporter import FakeContext, _deadline_after, fake_lambda  # noqa: F401 - fixture used by name
from test_lambda_handler import (  # noqa: F401 - fixtures used by name
    FID,
    TRIGGER_ID,
    _bulk_flows,
    _event,
    _failing_bitbucket,
    _flow_content,
    connect,
    quiet_git,
    s3,
)

NAMES = ("ResourcesExported", "ExportFailures", "GitPublishFailures", "BulkExportIncomplete")
UNKNOWN_QUEUE = connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000")


def _records(capsys):
    """Every EMF record printed since the last read."""
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"_aws"')]


def _metrics(capsys):
    """The metric values of the ONE EMF record the invocation printed."""
    records = _records(capsys)
    assert len(records) == 1, records
    return {name: records[0][name] for name in NAMES}


def _expected(**values):
    return {name: float(values.get(name, 0)) for name in NAMES}


def _flow_bulk_action():
    return {"action": "bulk_export", "instance_id": IID, "resource_types": ["contact_flow"]}


def _single_flow(connect, content=None):
    connect(flows={FID: {"Name": "Main IVR", "Type": "CONTACT_FLOW", "Content": content or _flow_content()}})


# --------------------------------------------------------------- single export
def test_single_export_emits_one_record_in_the_configured_namespace(s3, connect, capsys, monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "dev01-flow-exporter")
    monkeypatch.setenv("METRICS_NAMESPACE", "Custom/Promotion")
    _single_flow(connect)
    assert lambda_handler.handler(_event())["statusCode"] == 200
    (record,) = _records(capsys)
    assert {name: record[name] for name in NAMES} == _expected(ResourcesExported=1)
    directive = record["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "Custom/Promotion" and directive["Dimensions"] == [["Function"]]
    assert record["Function"] == "dev01-flow-exporter"
    assert sorted(m["Name"] for m in directive["Metrics"]) == sorted(NAMES)


def test_strict_mode_failure_is_counted_before_the_error_propagates(s3, connect, capsys):
    _single_flow(connect, _flow_content(UNKNOWN_QUEUE))
    with pytest.raises(UnresolvedResourceError):
        lambda_handler.handler(_event())
    assert _metrics(capsys) == _expected(ExportFailures=1)


def test_a_describe_error_is_an_export_failure_and_a_deleted_resource_is_not(s3, connect, capsys):
    client = connect(flows={})
    assert lambda_handler.handler(_event())["statusCode"] == 404  # deleted: nothing to export
    assert _metrics(capsys) == _expected()
    client.describe_contact_flow.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "DescribeContactFlow"
    )
    with pytest.raises(ClientError):
        lambda_handler.handler(_event())
    assert _metrics(capsys) == _expected(ExportFailures=1)


def test_required_git_failure_counts_the_publisher_and_the_written_export(s3, connect, capsys, monkeypatch):
    _single_flow(connect)
    _failing_bitbucket(monkeypatch)
    with pytest.raises(flow_exporter.GitPublishError):
        lambda_handler.handler(_event())
    # The S3 object was written; the failure is the Git target's, not the export's.
    assert _metrics(capsys) == _expected(ResourcesExported=1, GitPublishFailures=1)


@pytest.mark.parametrize(
    "message,required",
    [("network down", "false"), ("Authentication failed: CAPTCHA required", "true")],
    ids=["not-required", "captcha-lockout"],
)
def test_git_failures_that_do_not_raise_are_still_counted(s3, connect, capsys, monkeypatch, message, required):
    monkeypatch.setenv("GIT_PUBLISH_REQUIRED", required)
    _single_flow(connect)
    _failing_bitbucket(monkeypatch, message)
    assert lambda_handler.handler(_event())["statusCode"] == 200
    assert _metrics(capsys) == _expected(ResourcesExported=1, GitPublishFailures=1)


def test_rejected_and_skipped_invocations_emit_zeros(s3, connect, capsys):
    assert lambda_handler.handler({"source": "aws.s3"})["statusCode"] == 400
    assert _metrics(capsys) == _expected()
    assert lambda_handler.handler({"action": "delete_everything"})["statusCode"] == 400
    assert _metrics(capsys) == _expected()


@pytest.mark.parametrize(
    "request_fields",
    [{}, {"resource_types": ["queue"]}],
    ids=["no-instance-configured", "invalid-types"],
)
def test_rejected_bulk_export_request_is_counted_as_incomplete(connect, capsys, request_fields):
    """A reconciliation schedule that can never run must alarm, not just log a 400 every day."""
    connect(flows={})
    resp = lambda_handler.handler(dict({"action": "bulk_export"}, **request_fields))
    assert resp["statusCode"] == 400
    assert _metrics(capsys) == _expected(BulkExportIncomplete=1)


# --------------------------------------------------------------- bulk export
def test_bulk_per_item_failure_counts_written_and_failed_resources(s3, connect, quiet_git, capsys):
    flows = _bulk_flows()
    flows[FID]["Content"] = _flow_content(UNKNOWN_QUEUE)
    connect(flows=flows)
    resp = lambda_handler.handler(_flow_bulk_action())
    assert resp["statusCode"] == 207 and resp["body"]["failed"] == 1
    assert _metrics(capsys) == _expected(ResourcesExported=2, ExportFailures=1)


def test_bulk_git_failure_counts_the_resource_as_written(s3, connect, quiet_git, capsys, monkeypatch):
    connect(flows=_bulk_flows())
    real_push = flow_exporter.push_to_bitbucket

    def push(rtype, name, *args):
        if name == "FL-Hold":
            return {"success": False, "error_type": "bitbucket_error", "error": "network down"}
        return real_push(rtype, name, *args)

    monkeypatch.setattr(flow_exporter, "push_to_bitbucket", push)
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID))  # the magic trigger-name path
    assert resp["statusCode"] == 207
    assert _metrics(capsys) == _expected(ResourcesExported=3, GitPublishFailures=1)


def test_incomplete_run_that_scheduled_its_continuation_does_not_alarm(
    s3, connect, quiet_git, fake_lambda, capsys, monkeypatch
):
    connect(flows=_bulk_flows())
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=2)
    resp = lambda_handler.handler(_flow_bulk_action(), context)
    assert resp["body"]["incomplete"] is True and resp["body"]["continuation"]["sent"] is True
    assert _metrics(capsys) == _expected(ResourcesExported=2)


@pytest.mark.parametrize("cause", ["disabled", "invoke-failed"])
def test_incomplete_run_without_a_continuation_is_counted(
    s3, connect, quiet_git, fake_lambda, capsys, monkeypatch, cause
):
    connect(flows=_bulk_flows())
    if cause == "disabled":
        monkeypatch.setenv("BULK_EXPORT_CONTINUATION", "false")
    else:
        fake_lambda.fail = True
    context = FakeContext(remaining_ms=300_000)
    _deadline_after(monkeypatch, context, exports=1)
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID), context)  # one-type summary shape
    assert resp["body"]["incomplete"] is True and resp["body"]["continuation"]["sent"] is False
    assert _metrics(capsys) == _expected(ResourcesExported=1, BulkExportIncomplete=1)


def test_bulk_run_that_raises_is_counted_as_incomplete(s3, connect, quiet_git, capsys):
    client = connect(flows=_bulk_flows())
    client.list_contact_flows.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "ListContactFlows"
    )
    with pytest.raises(ClientError):
        lambda_handler.handler(_flow_bulk_action())
    assert _metrics(capsys) == _expected(BulkExportIncomplete=1)


def test_complete_bulk_run_over_all_types_emits_one_record(s3, connect, quiet_git, capsys, monkeypatch):
    monkeypatch.setenv("CONNECT_INSTANCE_ID", IID)
    connect(
        flows=_bulk_flows(),
        modules={"aaaaaaaa-0000-0000-0000-000000000012": {"Name": "MOD-Auth", "Content": json.dumps({"Actions": []})}},
        views={"v1": {"Name": "Profile", "Content": {"Template": "{}", "Actions": []}}},
    )
    assert lambda_handler.handler({"action": "bulk_export"}, FakeContext())["statusCode"] == 200
    assert _metrics(capsys) == _expected(ResourcesExported=5)


# --------------------------------------------------------------- metrics never fail an export
def test_a_metrics_failure_never_fails_or_masks_an_export(s3, connect, capsys, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("metrics broke")

    _single_flow(connect)
    monkeypatch.setattr(emf_metrics, "emit", broken)
    assert lambda_handler.handler(_event())["statusCode"] == 200
    monkeypatch.setattr(lambda_handler, "_invocation_metrics", broken)
    assert lambda_handler.handler(_event())["statusCode"] == 200
    _single_flow(connect, _flow_content(UNKNOWN_QUEUE))
    with pytest.raises(UnresolvedResourceError):  # the export's own error, not the metrics error
        lambda_handler.handler(_event())
    assert _records(capsys) == []
