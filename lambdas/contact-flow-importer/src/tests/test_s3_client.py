# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_s3_client.py — S3Client listing, version selection and archiving (moto S3)

Regressions locked down:
* ``list_flows`` / ``find_latest_flow_export`` stopped after scanning 1,000
  objects: 1,100 versions of "Alpha" hid "Zed" entirely and the newest Alpha
  was never seen. Listings now page through the whole prefix (safety cap
  ``LIST_MAX_OBJECTS``, reported as truncated).
* ``find_latest_flow_export`` normalised names without the exporter's
  unsafe-character rule, so "Main IVR (v2)" (stem ``Main_IVR__v2_``) was
  never found. Both sides go through ``connect_template.name_match_key``.
* Archiving moved only the imported key, so the next run picked the previous
  save. ``archive_imported`` also moves every OLDER version of the resource
  (never a newer one), and keeps the imported key in place when an older
  version could not be moved.
"""

import json
import logging
import os
import sys

import boto3
import pytest
from moto import mock_aws

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import retry_utils  # noqa: E402
from s3_client import S3Client  # noqa: E402

REGION = "us-east-1"
BUCKET = "export-bucket"
FOLDER = "connect-exports/contact-flows/dev01/11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in {
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "AWS_ACCESS_KEY_ID": "x",
        "AWS_SECRET_ACCESS_KEY": "x",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LIST_MAX_OBJECTS", raising=False)
    monkeypatch.delenv("ARCHIVE_ROOT", raising=False)
    monkeypatch.setattr(retry_utils.time, "sleep", lambda _s: None)


@pytest.fixture
def s3():
    with mock_aws():
        client = boto3.client("s3", region_name=REGION)
        client.create_bucket(Bucket=BUCKET)
        yield client


def _put(s3, key, body=None):
    s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(body or {"resource_name": "x", "content": {}}))


def _keys(s3):
    paginator = s3.get_paginator("list_objects_v2")
    return sorted(o["Key"] for page in paginator.paginate(Bucket=BUCKET) for o in page.get("Contents", []))


def _ts(i):
    """Distinct, ordered exporter timestamps."""
    return f"2026{1 + i // 28 // 24 % 12:02d}{1 + i // 24 % 28:02d}T{i % 24:02d}0000Z"


# --------------------------------------------------------------------------- listing (bug B)
def test_list_flows_pages_past_1000_objects(s3):
    for i in range(1100):
        _put(s3, f"{FOLDER}/Alpha_{_ts(i)}.json")
    _put(s3, f"{FOLDER}/Zed_20260101T000000Z.json")
    client = S3Client(client=s3)
    keys = client.list_flows(BUCKET, "connect-exports/")
    assert keys == [f"{FOLDER}/Alpha_{_ts(1099)}.json", f"{FOLDER}/Zed_20260101T000000Z.json"]
    assert client.listing_truncated is False
    assert client.find_latest_flow_export(BUCKET, "connect-exports/", "Alpha") == f"{FOLDER}/Alpha_{_ts(1099)}.json"
    assert client.find_latest_flow_export(BUCKET, "connect-exports/", "Zed") == f"{FOLDER}/Zed_20260101T000000Z.json"


def test_listing_cap_is_reported_as_truncated(s3, monkeypatch, caplog):
    for i in range(5):
        _put(s3, f"{FOLDER}/Alpha_{_ts(i)}.json")
    monkeypatch.setenv("LIST_MAX_OBJECTS", "3")
    client = S3Client(client=s3)
    with caplog.at_level(logging.ERROR):
        assert client.list_flows(BUCKET, "connect-exports/") == [f"{FOLDER}/Alpha_{_ts(2)}.json"]
    assert client.listing_truncated is True
    assert "LIST_MAX_OBJECTS" in caplog.text
    client.find_latest_flow_export(BUCKET, "connect-exports/", "Alpha")
    assert client.listing_truncated is True
    monkeypatch.setenv("LIST_MAX_OBJECTS", "10")
    assert client.list_flows(BUCKET, "connect-exports/") == [f"{FOLDER}/Alpha_{_ts(4)}.json"]
    assert client.listing_truncated is False  # the flag describes the latest listing only


def test_invalid_list_cap_falls_back_to_default(s3, monkeypatch):
    _put(s3, f"{FOLDER}/Alpha_{_ts(0)}.json")
    monkeypatch.setenv("LIST_MAX_OBJECTS", "lots")
    assert S3Client(client=s3).list_flows(BUCKET, "connect-exports/") == [f"{FOLDER}/Alpha_{_ts(0)}.json"]


def test_list_flows_skips_archive_manifest_and_non_json(s3):
    _put(s3, f"{FOLDER}/A_20260101T000000Z.json")
    _put(s3, f"{FOLDER}/manifest.json")
    _put(s3, f"{FOLDER}/notes.txt")
    _put(s3, f"archive/imported/2026/01/01/{FOLDER}/B_20260101T000000Z.json")
    assert S3Client(client=s3).list_flows(BUCKET, "") == [f"{FOLDER}/A_20260101T000000Z.json"]


# --------------------------------------------------------------------------- name matching (bug C)
def test_find_latest_matches_names_with_unsafe_characters(s3):
    _put(s3, f"{FOLDER}/Main_IVR__v2__20260101T000000Z.json")
    _put(s3, f"{FOLDER}/Main_IVR__v2__20260102T000000Z.json")
    _put(s3, f"{FOLDER}/Main_IVR_20260103T000000Z.json")
    client = S3Client(client=s3)
    latest = client.find_latest_flow_export(BUCKET, FOLDER, "Main IVR (v2)")
    assert latest == f"{FOLDER}/Main_IVR__v2__20260102T000000Z.json"
    assert client.find_latest_flow_export(BUCKET, FOLDER, "main ivr") == f"{FOLDER}/Main_IVR_20260103T000000Z.json"
    assert client.find_latest_flow_export(BUCKET, FOLDER, "Sales/Billing") is None
    assert client.find_latest_flow_export(BUCKET, FOLDER, "  ") is None


def test_git_style_keys_match_by_name(s3):
    _put(s3, "connect-exports/contact-flows/dev01/Main_IVR_(v2).json")
    client = S3Client(client=s3)
    assert (
        client.find_latest_flow_export(BUCKET, "connect-exports/", "Main IVR (v2)")
        == "connect-exports/contact-flows/dev01/Main_IVR_(v2).json"
    )


# --------------------------------------------------------------------------- versions and archive (bug A)
def test_archive_imported_moves_older_versions_never_newer(s3):
    for hour in ("09", "10", "11", "12"):
        _put(s3, f"{FOLDER}/A_20261029T{hour}0000Z.json")
    _put(s3, f"{FOLDER}/AB_20261029T080000Z.json")  # other resource, same prefix
    _put(s3, f"{FOLDER}/sub/A_20261029T080000Z.json")  # other folder
    client = S3Client(client=s3)
    outcome = client.archive_imported(BUCKET, [f"{FOLDER}/A_20261029T110000Z.json"])
    assert outcome == {"archived": 1, "superseded": 2, "kept": 0}
    remaining = [k for k in _keys(s3) if not k.startswith("archive/")]
    assert remaining == [
        f"{FOLDER}/AB_20261029T080000Z.json",
        f"{FOLDER}/A_20261029T120000Z.json",
        f"{FOLDER}/sub/A_20261029T080000Z.json",
    ]
    archived = [k for k in _keys(s3) if k.startswith("archive/")]
    assert sum(k.startswith("archive/imported/") and k.endswith("A_20261029T110000Z.json") for k in archived) == 1
    assert sorted(k.rsplit("/", 1)[-1] for k in archived if k.startswith("archive/superseded/")) == [
        "A_20261029T090000Z.json",
        "A_20261029T100000Z.json",
    ]


def test_archive_imported_matches_versions_case_insensitively(s3):
    _put(s3, f"{FOLDER}/main_ivr_20261029T090000Z.json")
    _put(s3, f"{FOLDER}/Main_IVR_20261029T100000Z.json")
    outcome = S3Client(client=s3).archive_imported(BUCKET, [f"{FOLDER}/Main_IVR_20261029T100000Z.json"])
    assert outcome == {"archived": 1, "superseded": 1, "kept": 0}
    assert all(k.startswith("archive/") for k in _keys(s3))


def test_archive_keeps_imported_key_when_an_older_version_cannot_move(s3, caplog):
    _put(s3, f"{FOLDER}/A_20261029T090000Z.json")
    _put(s3, f"{FOLDER}/A_20261029T100000Z.json")
    real_copy = s3.copy_object

    def copy(**kw):
        if kw["CopySource"]["Key"].endswith("090000Z.json"):
            raise RuntimeError("AccessDenied")
        return real_copy(**kw)

    s3.copy_object = copy
    with caplog.at_level(logging.ERROR):
        outcome = S3Client(client=s3).archive_imported(BUCKET, [f"{FOLDER}/A_20261029T100000Z.json"])
    # The next run must re-import the newest version (harmless), never fall back to the older one.
    assert outcome == {"archived": 0, "superseded": 0, "kept": 1}
    assert _keys(s3) == [f"{FOLDER}/A_20261029T090000Z.json", f"{FOLDER}/A_20261029T100000Z.json"]
    assert "left in place" in caplog.text


def test_archive_imported_lists_each_folder_once(s3):
    for name in ("A", "B", "C"):
        _put(s3, f"{FOLDER}/{name}_20261029T090000Z.json")
        _put(s3, f"{FOLDER}/{name}_20261029T100000Z.json")
    calls = []
    real_list = s3.list_objects_v2
    s3.list_objects_v2 = lambda **kw: calls.append(kw) or real_list(**kw)
    outcome = S3Client(client=s3).archive_imported(BUCKET, [f"{FOLDER}/{n}_20261029T100000Z.json" for n in "ABC"])
    assert outcome == {"archived": 3, "superseded": 3, "kept": 0}
    assert len(calls) == 1 and calls[0]["Prefix"] == f"{FOLDER}/"


def test_newer_version_finds_a_later_save_of_the_same_resource(s3):
    _put(s3, f"{FOLDER}/A_20261029T090000Z.json")
    _put(s3, f"{FOLDER}/A_20261029T100000Z.json")
    _put(s3, f"{FOLDER}/AB_20261029T110000Z.json")
    client = S3Client(client=s3)
    assert client.newer_version(BUCKET, f"{FOLDER}/A_20261029T090000Z.json") == f"{FOLDER}/A_20261029T100000Z.json"
    assert client.newer_version(BUCKET, f"{FOLDER}/A_20261029T100000Z.json") is None


def test_archive_object_moves_and_is_idempotent_for_archived_keys(s3):
    _put(s3, f"{FOLDER}/A_20261029T090000Z.json")
    client = S3Client(client=s3)
    target = client.archive_object(BUCKET, f"{FOLDER}/A_20261029T090000Z.json")
    assert target.startswith("archive/imported/") and _keys(s3) == [target]
    assert client.archive_object(BUCKET, target) == target


# --------------------------------------------------------------------------- reading
def test_get_flow_errors(s3):
    from utils.errors import FlowNotFoundError, FlowValidationError

    client = S3Client(client=s3)
    with pytest.raises(FlowNotFoundError):
        client.get_flow(BUCKET, "connect-exports/missing.json")
    s3.put_object(Bucket=BUCKET, Key="connect-exports/bad.json", Body=b"[1]")
    with pytest.raises(FlowValidationError):
        client.get_flow(BUCKET, "connect-exports/bad.json")
    s3.put_object(Bucket=BUCKET, Key="connect-exports/bom.json", Body="\ufeff{\"a\": 1}".encode("utf-8"))
    assert client.get_flow(BUCKET, "connect-exports/bom.json") == {"a": 1}
