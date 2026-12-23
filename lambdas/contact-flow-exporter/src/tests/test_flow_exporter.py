# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_flow_exporter.py — The single-resource pipeline below the handler

Drives ``flow_exporter.export_resource`` with a pre-described resource
(``resolved``) against moto S3, so S3-side behaviour is tested without a
Connect mock. Regressions locked down:

* Every save used to leave another ``<stem>_<ts>.json`` under the export
  prefix forever, so importer listings grew without bound. Older versions of
  the SAME resource now move to ``<ARCHIVE_ROOT>/superseded/<YYYY/MM/DD>/<key>``;
  newer versions and other resources sharing a name prefix never move, and
  archiving can never fail the export.
"""

import json
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

import flow_exporter
from conftest import IID, REGION

FID = "aaaaaaaa-0000-0000-0000-000000000010"
BUCKET = "export-bucket"
DIRECTORY = f"connect-exports/contact-flows/dev01/{IID}"


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket=BUCKET)
        yield client


def _seed(s3, *names):
    for name in names:
        s3.put_object(Bucket=BUCKET, Key=f"{DIRECTORY}/{name}", Body=b"{}")


def _keys(s3, prefix=""):
    return sorted(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix).get("Contents", []))


def _export(name="Main IVR", ts="20260301T120000Z", status="PUBLISHED"):
    info = {"status": status, "contact_flow_type": "CONTACT_FLOW", "description": ""}
    return flow_exporter.export_resource(
        "UpdateContactFlowContent",
        "contact_flow",
        IID,
        FID,
        connect_client=MagicMock(),
        timestamp=ts,
        resolved=({"Actions": []}, name, info),
    )


def test_older_versions_move_to_the_archive_and_newer_ones_stay(s3):
    _seed(
        s3,
        "Main_IVR_20260101T000000Z.json",  # older -> archived
        "Main_IVR_20260201T000000Z.json",  # older -> archived
        "Main_IVR_20260401T000000Z.json",  # NEWER (an export that overtook this one) -> stays
        "Main_IVR_Extended_20250101T000000Z.json",  # another resource sharing the prefix -> stays
        "Main_IVR.json",  # not a timestamped export -> stays
    )
    result = _export()
    assert result["success"] and result["superseded_archived"] == 2
    assert _keys(s3, DIRECTORY) == [
        f"{DIRECTORY}/Main_IVR.json",
        f"{DIRECTORY}/Main_IVR_20260301T120000Z.json",
        f"{DIRECTORY}/Main_IVR_20260401T000000Z.json",
        f"{DIRECTORY}/Main_IVR_Extended_20250101T000000Z.json",
    ]
    archived = _keys(s3, "archive/")
    assert archived == [
        f"archive/superseded/2026/03/01/{DIRECTORY}/Main_IVR_20260101T000000Z.json",
        f"archive/superseded/2026/03/01/{DIRECTORY}/Main_IVR_20260201T000000Z.json",
    ]
    assert s3.head_object(Bucket=BUCKET, Key=archived[0])["ServerSideEncryption"] == "AES256"


def test_archive_root_is_configurable_and_archiving_can_be_disabled(s3, monkeypatch):
    _seed(s3, "Main_IVR_20260101T000000Z.json")
    monkeypatch.setenv("ARCHIVE_SUPERSEDED_EXPORTS", "false")
    assert _export()["superseded_archived"] == 0
    assert f"{DIRECTORY}/Main_IVR_20260101T000000Z.json" in _keys(s3)
    monkeypatch.setenv("ARCHIVE_SUPERSEDED_EXPORTS", "true")
    monkeypatch.setenv("ARCHIVE_ROOT", "/old-exports/")
    assert _export(ts="20260302T000000Z")["superseded_archived"] == 2
    assert all(key.startswith("old-exports/superseded/2026/03/02/") for key in _keys(s3, "old-exports/"))


@pytest.mark.parametrize("root", ["", "../outside", "archive/../x", "a//b"])
def test_unsafe_archive_root_is_refused(s3, monkeypatch, root):
    monkeypatch.setenv("ARCHIVE_ROOT", root)
    _seed(s3, "Main_IVR_20260101T000000Z.json")
    assert _export()["superseded_archived"] == 0
    assert f"{DIRECTORY}/Main_IVR_20260101T000000Z.json" in _keys(s3)


def test_archive_failure_never_fails_the_export(s3, monkeypatch):
    _seed(s3, "Main_IVR_20260101T000000Z.json")
    real_client = boto3.client("s3", region_name=REGION)

    class NoCopy:
        def __getattr__(self, name):
            return getattr(real_client, name)

        def copy_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "CopyObject")

    monkeypatch.setattr(flow_exporter, "_S3_CLIENT", NoCopy())
    result = _export()
    assert result["success"] and result["superseded_archived"] == 0
    assert f"{DIRECTORY}/Main_IVR_20260301T120000Z.json" in _keys(s3)
    assert f"{DIRECTORY}/Main_IVR_20260101T000000Z.json" in _keys(s3)  # left for the next export


def test_a_large_backlog_is_drained_oldest_first_over_several_exports(s3, monkeypatch):
    monkeypatch.setattr(flow_exporter, "_MAX_SUPERSEDED_PER_EXPORT", 2)
    _seed(s3, *(f"Main_IVR_2026010{day}T000000Z.json" for day in range(1, 4)))
    assert _export()["superseded_archived"] == 2
    assert [k.rsplit("/", 1)[-1] for k in _keys(s3, DIRECTORY)] == [
        "Main_IVR_20260103T000000Z.json",
        "Main_IVR_20260301T120000Z.json",
    ]
    assert _export(ts="20260301T120001Z")["superseded_archived"] == 2


def test_exported_object_is_the_schema_v2_payload(s3):
    result = _export(status="SAVED")
    payload = json.loads(s3.get_object(Bucket=BUCKET, Key=result["s3_key"])["Body"].read())
    assert payload["schema_version"] == 2 and payload["status"] == "SAVED" and payload["references"] == {}
    assert payload["changed_by"] is None and payload["source_event_id"] is None  # no triggering event
