# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_lambda_handler.py — Handler-level tests: routing, env validation, single and bulk export

Exercises the whole exporter through ``handler`` with moto S3 and a MagicMock
Connect client. Regressions locked down:

* ``NO_PROXY`` is OVERWRITTEN, not merged - a stale inherited value once routed
  Secrets Manager through the proxy and the call failed with
  ``AccessDeniedException ... because no resource-based policy allows`` (the
  proxy nulled ``aws:sourceVpce``).
* Bulk export lists all 10 ContactFlowTypes one type at a time, de-duplicates,
  and never exports the trigger flow itself.
* A Git push failure never fails the S3 export; one bad flow in a bulk run
  never stops the others and its Git file is never pruned.
* Strict mode raises ``UnresolvedResourceError`` and writes nothing to S3.
"""

import json
import os
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

import bitbucket_publisher
import bulk_exporter
import connect_api_client
import connect_template
import flow_exporter
import lambda_handler
from arn_substitution import UnresolvedResourceError, _make_placeholder
from conftest import ACCT, IID, REGION, connect_arn

FID = "aaaaaaaa-0000-0000-0000-000000000010"
QID = "aaaaaaaa-0000-0000-0000-000000000011"
MID = "aaaaaaaa-0000-0000-0000-000000000012"
TRIGGER_ID = "aaaaaaaa-0000-0000-0000-0000000000ff"


def _flow_content(queue_arn=None):
    params = {"QueueId": queue_arn or connect_arn("queue", QID)}
    return json.dumps(
        {
            "Version": "2019-10-30",
            "StartAction": "a1",
            "Actions": [
                {
                    "Identifier": "a1",
                    "Type": "UpdateContactTargetQueue",
                    "Parameters": params,
                    "Transitions": {"NextAction": "a2"},
                },
                {
                    "Identifier": "a2",
                    "Type": "InvokeLambdaFunction",
                    "Parameters": {"LambdaFunctionARN": f"arn:aws:lambda:{REGION}:{ACCT}:function:dev01-fn"},
                },
            ],
        }
    )


def _connect_mock(flows=None, modules=None, views=None):
    """MagicMock Connect client backed by simple dicts."""
    flows = flows or {}
    modules = modules or {}
    client = MagicMock()

    def describe_contact_flow(InstanceId, ContactFlowId):
        if ContactFlowId not in flows:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "nf"}}, "Describe")
        return {"ContactFlow": dict(flows[ContactFlowId], Id=ContactFlowId)}

    def list_contact_flows(InstanceId, ContactFlowTypes, **kw):
        # Same flow under two type filters exercises de-duplication.
        return {
            "ContactFlowSummaryList": [
                {
                    "Id": fid,
                    "Name": f["Name"],
                    "ContactFlowType": f.get("Type"),
                    "ContactFlowState": f.get("State", "ACTIVE"),
                }
                for fid, f in flows.items()
                if f.get("Type") in ContactFlowTypes or (fid == FID and "CUSTOMER_QUEUE" in ContactFlowTypes)
            ]
        }

    client.describe_contact_flow.side_effect = describe_contact_flow
    client.list_contact_flows.side_effect = list_contact_flows
    client.list_queues.return_value = {"QueueSummaryList": [{"Id": QID, "Name": "Sales"}]}
    client.list_contact_flow_modules.return_value = {
        "ContactFlowModulesSummaryList": [
            {"Id": mid, "Name": m["Name"], "State": "ACTIVE"} for mid, m in modules.items()
        ]
    }
    client.describe_contact_flow_module.side_effect = lambda InstanceId, ContactFlowModuleId: {
        "ContactFlowModule": dict(modules[ContactFlowModuleId], Id=ContactFlowModuleId)
    }
    client.list_views.return_value = {
        "ViewsSummaryList": [{"Id": vid, "Name": v["Name"], "Status": "PUBLISHED"} for vid, v in (views or {}).items()]
    }
    client.describe_view.side_effect = lambda InstanceId, ViewId: {"View": dict((views or {})[ViewId], Id=ViewId)}
    client.list_data_tables.return_value = {"DataTableSummaryList": []}
    return client


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket="export-bucket")
        yield client


@pytest.fixture
def connect(monkeypatch):
    def install(**kwargs):
        client = _connect_mock(**kwargs)
        # Seed the cached client so every ``_get_boto3_clients`` caller sees the mock.
        monkeypatch.setattr(connect_api_client, "_CONNECT_CLIENT", client)
        return client

    return install


@pytest.fixture
def quiet_git(monkeypatch):
    """Record manifest pushes and deletion mirroring instead of touching Git."""
    record = {"manifest": [], "mirror": []}
    monkeypatch.setattr(
        bulk_exporter,
        "push_manifest_to_bitbucket",
        lambda entries, *a: record["manifest"].append(entries) or {"success": True},
    )
    monkeypatch.setattr(
        bulk_exporter, "_maybe_mirror_deletions", lambda rtype, kept, *a: record["mirror"].append((rtype, list(kept)))
    )
    return record


def _event(event_name="UpdateContactFlowContent", rid=FID, **request):
    params = {"instanceId": IID, "contactFlowId": rid}
    params.update(request)
    return {
        "source": "aws.connect",
        "detail-type": "AWS API Call via CloudTrail",
        "detail": {"eventName": event_name, "requestParameters": params, "responseElements": {}},
    }


def _objects(s3):
    return [o["Key"] for o in s3.list_objects_v2(Bucket="export-bucket").get("Contents", [])]


# --------------------------------------------------------------- env validation / routing / proxy
def test_missing_env_returns_configuration_error(monkeypatch):
    monkeypatch.delenv("S3_BUCKET")
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 500 and resp["body"]["missing"] == ["S3_BUCKET"]


def test_unsupported_event_and_missing_id_rejected():
    assert lambda_handler.handler({"source": "aws.s3"})["statusCode"] == 400
    event = _event()
    event["detail"]["requestParameters"] = {"instanceId": IID}
    assert lambda_handler.handler(event)["statusCode"] == 400


def test_failed_api_call_event_is_skipped_not_an_error(s3, connect):
    """CloudTrail records rejected calls too; they carry an errorCode and no resource ID."""
    event = _event("CreateContactFlow")
    event["detail"]["errorCode"] = "InvalidContactFlowException"
    event["detail"]["requestParameters"] = {"instanceId": IID, "name": "bad flow"}
    resp = lambda_handler.handler(event)
    assert resp["statusCode"] == 200 and resp["body"]["skipped"] is True
    assert "InvalidContactFlowException" in resp["body"]["reason"]
    assert _objects(s3) == []


def test_deleted_resource_returns_404(s3, connect):
    connect(flows={})
    assert lambda_handler.handler(_event())["statusCode"] == 404


def test_proxy_setup_overwrites_no_proxy_and_discards_inherited_value(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp:8080")
    monkeypatch.setenv("NO_PROXY", "internal.corp")
    monkeypatch.setenv("no_proxy", "internal.corp")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    lambda_handler._setup_proxy_environment()
    no_proxy = os.environ["NO_PROXY"].split(",")
    assert "internal.corp" not in no_proxy  # discarded on purpose (stale inherited value)
    assert os.environ["no_proxy"] == os.environ["NO_PROXY"]
    for entry in (
        "169.254.169.254",
        "169.254.170.2",
        "localhost",
        "127.0.0.1",
        ".corp.example.com",
        ".srv.corp.example.com",
        f".secretsmanager.{REGION}.amazonaws.com",
        f"secretsmanager.{REGION}.amazonaws.com",
        f"s3.{REGION}.amazonaws.com",
    ):
        assert entry in no_proxy, entry
    assert os.environ["HTTP_PROXY"] == "http://proxy.corp:8080"  # filled only because unset
    source = open(lambda_handler.__file__, encoding="utf-8").read()
    assert source.index("\n_setup_proxy_environment()\n") < source.index("from botocore")


# --------------------------------------------------------------- single export
def test_single_export_writes_portable_payload_to_s3(s3, connect):
    connect(flows={FID: {"Name": "Main_Inbound_Flow", "Type": "CUSTOMER_QUEUE", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event(contactFlowId=f"{FID}%253A%2524SAVED"))
    assert resp["statusCode"] == 200
    keys = _objects(s3)
    assert len(keys) == 1
    assert keys[0].startswith(f"connect-exports/contact-flows/dev01/{IID}/Main_Inbound_Flow_")
    payload = json.loads(s3.get_object(Bucket="export-bucket", Key=keys[0])["Body"].read())
    assert payload["schema_version"] == 2 and payload["status"] == "PUBLISHED"
    assert payload["contact_flow_type"] == "CUSTOMER_QUEUE"
    assert payload["arn_substitutions"] == {"queue": 1, "lambda": 1}
    assert payload["content_source"] == "describe_api"
    text = json.dumps(payload["content"])
    assert IID not in text and _make_placeholder("queue", "Sales") in text


def test_single_export_retries_a_transient_s3_error(s3, connect, monkeypatch):
    import flow_exporter
    import retry_utils

    monkeypatch.setattr(retry_utils.time, "sleep", lambda _s: None)
    calls = []

    class FlakyS3:
        def put_object(self, **kw):
            calls.append(kw["Key"])
            if len(calls) == 1:
                raise ClientError({"Error": {"Code": "SlowDown"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "PutObject")
            return s3.put_object(**kw)

    monkeypatch.setattr(flow_exporter, "_S3_CLIENT", FlakyS3())
    connect(flows={FID: {"Name": "Main_Inbound_Flow", "Type": "CUSTOMER_QUEUE", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200
    assert len(calls) == 2 and calls[0] == calls[1]  # retried with the same key
    assert _objects(s3) == [calls[0]]


def test_proxy_setup_with_only_lowercase_https_proxy(monkeypatch):
    """Only https_proxy set (no HTTP_PROXY/http_proxy): both upper-case names get its value, never None."""
    for var in ("HTTPS_PROXY", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("https_proxy", "http://proxy.corp:8080")
    lambda_handler._setup_proxy_environment()
    assert os.environ["HTTP_PROXY"] == os.environ["HTTPS_PROXY"] == "http://proxy.corp:8080"


def test_single_export_also_lands_in_codecommit_when_configured(s3, connect, monkeypatch):
    """CloudTrail event -> handler -> S3 AND CodeCommit, in the layout the importer/pipeline read."""
    import codecommit_publisher
    from test_codecommit_publisher import FakeCodeCommit

    repo = FakeCodeCommit()
    monkeypatch.setattr(codecommit_publisher, "_client", repo)
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    connect(flows={FID: {"Name": "Main Inbound Flow", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event(contactFlowId=FID))
    assert resp["statusCode"] == 200
    assert resp["body"]["codecommit"]["changed"] is True and resp["body"]["codecommit"]["path"] == "contact-flows/Main_Inbound_Flow.json"
    doc = json.loads(repo.commits[-1][1]["contact-flows/Main_Inbound_Flow.json"])
    assert doc["resource_name"] == "Main Inbound Flow" and doc["type"] == "CONTACT_FLOW"
    assert IID not in json.dumps(doc["content"])  # same portable (placeholder) content as the S3 copy
    assert len(_objects(s3)) == 1  # S3 remains the system of record


def test_codecommit_failure_raises_after_the_s3_write_unless_not_required(s3, connect, monkeypatch):
    import codecommit_publisher
    from test_codecommit_publisher import FakeCodeCommit

    monkeypatch.setattr(codecommit_publisher, "_client", FakeCodeCommit(exists=False))
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    with pytest.raises(flow_exporter.GitPublishError) as raised:
        lambda_handler.handler(_event(contactFlowId=FID))
    assert raised.value.result["codecommit"]["error_type"] == "codecommit_config"
    assert _objects(s3) == [raised.value.result["s3_key"]]  # S3 (system of record) was written first
    monkeypatch.setenv("GIT_PUBLISH_REQUIRED", "false")
    resp = lambda_handler.handler(_event(contactFlowId=FID))
    assert resp["statusCode"] == 200 and resp["body"]["codecommit"]["error_type"] == "codecommit_config"
    assert resp["body"]["git_publish_failures"] == 1


def _payload(s3, key):
    return json.loads(s3.get_object(Bucket="export-bucket", Key=key)["Body"].read())


def _audited_event(rid=FID, event_id="ev-1", when="2026-01-01T10:00:00Z", **request):
    event = _event(rid=rid, **request)
    event["id"] = "eventbridge-envelope-id"
    event["detail"].update(
        {
            "eventID": event_id,
            "eventTime": when,
            "userIdentity": {"arn": "arn:aws:sts::123456789012:assumed-role/ConnectAdmin/jane.doe"},
        }
    )
    return event


def test_event_request_content_is_never_exported(s3, connect):
    """The CloudTrail request content is a stale snapshot of one save; only Describe is exported."""
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    stale = _flow_content(connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000"))
    # Strict mode would raise on the stale content's unknown queue had it been used.
    resp = lambda_handler.handler(_event(content=stale, name="F"))
    assert resp["statusCode"] == 200 and resp["body"]["content_source"] == "describe_api"
    content = json.dumps(_payload(s3, resp["body"]["s3_key"])["content"])
    assert _make_placeholder("queue", "Sales") in content and "bbbbbbbb" not in content


def test_reordered_events_converge_to_the_describe_state(s3, connect, monkeypatch):
    """Save 1 and save 2 delivered in reverse order (async retry): S3 and Git end at the current state."""
    import codecommit_publisher
    from test_codecommit_publisher import FakeCodeCommit

    repo = FakeCodeCommit()
    monkeypatch.setattr(codecommit_publisher, "_client", repo)
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    first_save = _flow_content(connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000"))
    current = _flow_content()  # save 2 is what Connect holds now
    connect(flows={FID: {"Name": "Main IVR", "Type": "CONTACT_FLOW", "Content": current}})
    timestamps = iter(["20260101T100002Z", "20260101T100003Z"])
    real_export = flow_exporter.export_resource
    monkeypatch.setattr(
        lambda_handler, "export_resource", lambda *a, **k: real_export(*a, **dict(k, timestamp=next(timestamps)))
    )
    late_second = lambda_handler.handler(_audited_event(event_id="save-2", content=current))
    late_first = lambda_handler.handler(_audited_event(event_id="save-1", content=first_save))
    assert late_second["statusCode"] == late_first["statusCode"] == 200
    newest = late_first["body"]["s3_key"]
    assert [k for k in _objects(s3) if k.startswith("connect-exports/")] == [newest]  # the older one is archived
    newest_content = _payload(s3, newest)["content"]
    archived = f"archive/superseded/2026/01/01/{late_second['body']['s3_key']}"
    assert newest_content == _payload(s3, archived)["content"]
    assert _make_placeholder("queue", "Sales") in json.dumps(newest_content)
    assert "bbbbbbbb" not in json.dumps(newest_content)
    assert repo.stored("contact-flows/Main_IVR.json")["content"] == newest_content
    assert len(repo.commits) == 1  # the late, older event found Git already current: no commit


def test_published_flow_is_described_by_bare_id_only(s3, connect):
    """A ``:$SAVED`` qualifier in the event is stripped: once published, drafts are never exported."""
    flow = {"Name": "F", "Type": "CONTACT_FLOW", "Status": "PUBLISHED", "Content": _flow_content()}
    client = connect(flows={FID: flow})
    resp = lambda_handler.handler(_event(contactFlowId=f"{FID}:$SAVED"))
    assert resp["statusCode"] == 200 and resp["body"]["status"] == "PUBLISHED"
    assert [c.kwargs["ContactFlowId"] for c in client.describe_contact_flow.call_args_list] == [FID]


def test_saved_only_flow_exports_with_status_saved(s3, connect, monkeypatch):
    captured = {}
    monkeypatch.setattr(
        flow_exporter, "push_to_bitbucket", lambda rtype, name, doc, *a: captured.update(doc) or {"success": True}
    )
    connect(flows={FID: {"Name": "Draft", "Type": "CONTACT_FLOW", "Status": "SAVED", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200 and resp["body"]["status"] == "SAVED"
    assert _payload(s3, resp["body"]["s3_key"])["status"] == "SAVED"
    document = bitbucket_publisher._extract_flow_content("contact_flow", captured)
    assert document["status"] == "SAVED" and connect_template.is_unpublished(document)


def test_never_published_flow_reads_saved_content_and_records_saved(s3, connect):
    """DescribeContactFlow may refuse a never-published flow; its saved content is then exported as SAVED."""
    client = connect(flows={})
    calls = []

    def describe(InstanceId, ContactFlowId):
        calls.append(ContactFlowId)
        if ContactFlowId == FID:
            raise ClientError({"Error": {"Code": "ContactFlowNotPublishedException", "Message": "x"}}, "Describe")
        # Even if the response claimed PUBLISHED, a flow with no published content is a draft.
        return {"ContactFlow": {"Id": FID, "Name": "Draft", "Type": "CONTACT_FLOW", "Status": "PUBLISHED",
                                "Content": _flow_content()}}  # fmt: skip

    client.describe_contact_flow.side_effect = describe
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200 and resp["body"]["status"] == "SAVED"
    assert calls == [FID, f"{FID}:$SAVED"]


def test_unpublished_view_exports_saved_content_and_deleted_view_is_404(s3, connect):
    client = connect(views={})
    saved = {"Id": "v1", "Name": "Draft View", "Status": "SAVED", "Content": {"Template": "{}", "Actions": []}}
    deleted = set()

    def describe_view(InstanceId, ViewId):
        if ViewId == "v1:$SAVED" and "v1" not in deleted:
            return {"View": saved}
        raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "unpublished"}}, "DescribeView")

    client.describe_view.side_effect = describe_view
    event = _event("UpdateViewContent")
    event["detail"]["requestParameters"] = {"instanceId": IID, "viewId": "v1"}
    resp = lambda_handler.handler(event)
    assert resp["statusCode"] == 200 and resp["body"]["status"] == "SAVED"
    deleted.add("v1")
    assert lambda_handler.handler(event)["statusCode"] == 404


def test_s3_payload_is_schema_v2_with_audit_fields(s3, connect):
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    resp = lambda_handler.handler(_audited_event())
    payload = _payload(s3, resp["body"]["s3_key"])
    assert payload["schema_version"] == 2 and payload["status"] == "PUBLISHED"
    assert payload["changed_by"] == "arn:aws:sts::123456789012:assumed-role/ConnectAdmin/jane.doe"
    assert (payload["source_event_time"], payload["source_event_id"]) == ("2026-01-01T10:00:00Z", "ev-1")
    assert payload["references"] == {
        _make_placeholder("queue", "Sales"): {"type": "queue", "name": "Sales"},
        _make_placeholder("lambda", "dev01-fn"): {"type": "lambda", "name": "dev01-fn"},
    }
    # Existing payload fields are kept for readers of schema v1.
    for field in ("event_name", "resource_id", "resource_name", "exported_at", "arn_substitutions", "content_source"):
        assert field in payload, field


def test_audit_fields_fall_back_to_the_envelope_and_ignore_non_strings():
    event = {"id": "eb-1", "time": "2026-01-01T00:00:00Z", "detail": {"userIdentity": {"arn": 42}}}
    assert lambda_handler._event_audit(event) == {
        "changed_by": None,
        "source_event_time": "2026-01-01T00:00:00Z",
        "source_event_id": "eb-1",
    }
    assert lambda_handler._event_audit({"detail": "x"})["changed_by"] is None


def test_substitution_can_be_disabled(s3, connect, monkeypatch):
    monkeypatch.setenv("ENABLE_ARN_SUBSTITUTION", "false")
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event())
    assert resp["body"]["arn_substitutions"] == {}


def test_strict_mode_unresolved_fails_loudly(s3, connect):
    unknown = connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000")
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content(unknown)}})
    with pytest.raises(UnresolvedResourceError):
        lambda_handler.handler(_event())
    assert _objects(s3) == []


def _failing_bitbucket(monkeypatch, message="network down"):
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_BASE_URL", "https://bitbucket.example")
    monkeypatch.setenv("BITBUCKET_PROJECT", "p")
    monkeypatch.setenv("BITBUCKET_REPO", "r")
    monkeypatch.setenv("BITBUCKET_PAT", "tok")
    monkeypatch.setattr(
        bitbucket_publisher,
        "_write_commit_push_with_reclone",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(message)),
    )


def test_git_failure_raises_after_the_s3_object_exists(s3, connect, monkeypatch):
    """The pipeline promotes from Git: a failed push must fail the invocation (async retry, then DLQ)."""
    import codecommit_publisher
    from test_codecommit_publisher import FakeCodeCommit

    repo = FakeCodeCommit()
    monkeypatch.setattr(codecommit_publisher, "_client", repo)
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    _failing_bitbucket(monkeypatch)
    with pytest.raises(flow_exporter.GitPublishError, match="bitbucket") as raised:
        lambda_handler.handler(_event())
    key = raised.value.result["s3_key"]
    assert _objects(s3) == [key] and _payload(s3, key)["resource_name"] == "F"
    assert raised.value.failures == 1
    assert "contact-flows/F.json" in repo.commits[-1][1]  # the other publisher still ran


def test_git_failure_is_reported_not_raised_when_not_required(s3, connect, monkeypatch):
    monkeypatch.setenv("GIT_PUBLISH_REQUIRED", "false")
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    _failing_bitbucket(monkeypatch)
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200 and resp["body"]["success"] is True
    assert resp["body"]["git"]["success"] is False and resp["body"]["git_publish_failures"] == 1
    assert len(_objects(s3)) == 1


def test_captcha_lockout_is_counted_but_never_raised(s3, connect, monkeypatch):
    """Retrying cannot clear a CAPTCHA lockout (it extends it), so it never fails the invocation."""
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    _failing_bitbucket(monkeypatch, "Authentication failed: CAPTCHA required")
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200 and resp["body"]["git"]["error_type"] == "bitbucket_account_locked"
    assert resp["body"]["git_publish_failures"] == 1


def test_unconfigured_publishers_are_not_failures(s3, connect):
    connect(flows={FID: {"Name": "F", "Type": "CONTACT_FLOW", "Content": _flow_content()}})
    resp = lambda_handler.handler(_event())
    assert resp["statusCode"] == 200 and resp["body"]["git_publish_failures"] == 0
    assert resp["body"]["git"]["skipped"] and resp["body"]["codecommit"]["skipped"]


def test_bulk_records_a_git_failure_and_carries_on(s3, connect, quiet_git, monkeypatch):
    connect(flows=_bulk_flows())
    real_push = flow_exporter.push_to_bitbucket

    def push(rtype, name, *args):
        if name == "FL-Hold":
            return {"success": False, "error_type": "bitbucket_error", "error": "network down"}
        return real_push(rtype, name, *args)

    monkeypatch.setattr(flow_exporter, "push_to_bitbucket", push)
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID))
    body = resp["body"]
    assert resp["statusCode"] == 207 and body["exported"] == 2 and body["failed"] == 1
    failure = body["failures"][0]
    assert failure["error_type"] == "git_publish" and failure["resource_name"] == "FL-Hold"
    assert "FL-Hold" in quiet_git["mirror"][0][1]  # a Git failure is never evidence of a deletion
    assert any("FL-Hold" in key for key in _objects(s3))  # the S3 export was written


def test_module_export_keeps_settings(s3, connect, monkeypatch):
    connect(
        modules={
            MID: {
                "Name": "MOD-Auth",
                "Content": json.dumps({"Actions": []}),
                "Settings": '{"InputParameters":[]}',
                "ExternalInvocationConfiguration": {"Enabled": True},
            }
        }
    )
    captured = {}
    monkeypatch.setattr(
        flow_exporter,
        "push_to_bitbucket",
        lambda rtype, name, payload, iid, env: captured.update(payload) or {"success": True},
    )
    event = _event("UpdateContactFlowModuleContent")
    event["detail"]["requestParameters"] = {"instanceId": IID, "contactFlowModuleId": MID}
    assert lambda_handler.handler(event)["statusCode"] == 200
    assert captured["module_settings"] == '{"InputParameters":[]}'
    assert captured["external_invocation_configuration"] == {"Enabled": True}


# --------------------------------------------------------------- bulk export
def _bulk_flows():
    return {
        TRIGGER_ID: {"Name": "rd-flow-bulk-20261029", "Type": "CONTACT_FLOW", "Content": _flow_content()},
        FID: {"Name": "Main_Inbound_Flow", "Type": "CONTACT_FLOW", "Content": _flow_content()},
        "aaaaaaaa-0000-0000-0000-000000000020": {"Name": "FL-Hold", "Type": "AGENT_HOLD", "Content": _flow_content()},
        "aaaaaaaa-0000-0000-0000-000000000021": {
            "Name": "Old",
            "Type": "CONTACT_FLOW",
            "State": "ARCHIVED",
            "Content": _flow_content(),
        },
        "aaaaaaaa-0000-0000-0000-000000000022": {
            "Name": "Campaign-Flow",
            "Type": "CAMPAIGN",
            "Content": _flow_content(),
        },
    }


def test_bulk_trigger_exports_all_but_never_itself(s3, connect, quiet_git, monkeypatch):
    connect(flows=_bulk_flows())
    pushed = []
    monkeypatch.setattr(
        flow_exporter, "push_to_bitbucket", lambda rtype, name, *a: pushed.append(name) or {"success": True}
    )
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID))
    body = resp["body"]
    assert resp["statusCode"] == 200 and body["bulk"] is True
    assert body["exported_names"] == ["Campaign-Flow", "FL-Hold", "Main_Inbound_Flow"]  # de-duplicated
    assert not any("rd-flow-bulk" in k for k in _objects(s3))
    assert "rd-flow-bulk-20261029" not in pushed and len(pushed) == 3
    assert quiet_git["mirror"] == [("contact_flow", ["Campaign-Flow", "FL-Hold", "Main_Inbound_Flow"])]
    assert len(quiet_git["manifest"][0]) == 3


def test_bulk_lists_each_of_the_ten_flow_types(s3, connect, quiet_git):
    client = connect(flows=_bulk_flows())
    lambda_handler.handler(_event(rid=TRIGGER_ID))
    listed_types = [c.kwargs["ContactFlowTypes"] for c in client.list_contact_flows.call_args_list]
    assert [t[0] for t in listed_types] == bulk_exporter._ALL_FLOW_TYPES
    assert len(bulk_exporter._ALL_FLOW_TYPES) == 10 and "CAMPAIGN" in bulk_exporter._ALL_FLOW_TYPES


def test_bulk_failure_of_one_flow_keeps_others_and_keeps_its_git_file(s3, connect, quiet_git):
    flows = _bulk_flows()
    flows[FID]["Content"] = _flow_content(connect_arn("queue", "bbbbbbbb-0000-0000-0000-000000000000"))
    connect(flows=flows)
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID))
    assert resp["statusCode"] == 207
    assert resp["body"]["failed"] == 1 and resp["body"]["exported"] == 2
    assert resp["body"]["failures"][0]["error_type"] == "unresolved_resource"
    assert "Main_Inbound_Flow" in quiet_git["mirror"][0][1]  # failed export must not be pruned


def test_module_and_view_triggers_route_to_their_bulk_export(s3, connect, quiet_git):
    module_trigger = "aaaaaaaa-0000-0000-0000-0000000000fe"
    connect(
        modules={MID: {"Name": "MOD-Auth", "Content": json.dumps({"Actions": []})}},
        views={"v1": {"Name": "Profile", "Content": {"Template": "{}", "Actions": []}}},
        flows={
            TRIGGER_ID: {"Name": "rd-view-bulk", "Type": "CONTACT_FLOW", "Content": _flow_content()},
            module_trigger: {"Name": "rd-module-bulk-1", "Type": "CONTACT_FLOW", "Content": _flow_content()},
        },
    )
    resp = lambda_handler.handler(_event(rid=module_trigger))  # a FLOW named rd-module-bulk exports modules
    assert resp["statusCode"] == 200 and resp["body"]["exported_names"] == ["MOD-Auth"]
    resp = lambda_handler.handler(_event(rid=TRIGGER_ID))  # a FLOW named rd-view-bulk exports views
    assert resp["body"]["resource_type"] == "view" and resp["body"]["exported_names"] == ["Profile"]
    assert ("view", ["Profile"]) in quiet_git["mirror"]


def test_view_export_tokenises_template_data_table_ids(s3, connect):
    dt_id = "dddddddd-0000-0000-0000-000000000001"
    client = connect(
        views={
            "v1": {
                "Name": "Profile",
                "Content": {"Template": json.dumps({"Body": {"table": dt_id}}), "Actions": ["Submit"]},
            }
        }
    )
    client.list_data_tables.return_value = {"DataTableSummaryList": [{"Id": dt_id, "Name": "Holidays"}]}
    event = _event("UpdateViewContent")
    event["detail"]["requestParameters"] = {"instanceId": IID, "viewId": "v1"}
    resp = lambda_handler.handler(event)
    assert resp["statusCode"] == 200 and resp["body"]["arn_substitutions"] == {"data_table": 1}
    payload = json.loads(s3.get_object(Bucket="export-bucket", Key=_objects(s3)[0])["Body"].read())
    assert dt_id not in payload["content"]["Template"]
