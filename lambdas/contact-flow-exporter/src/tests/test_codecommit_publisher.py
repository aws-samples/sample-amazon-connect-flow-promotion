# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Tests for codecommit_publisher and its wiring into the exporter.

An in-memory fake of the CodeCommit API stands in for AWS: one repo, one branch,
linear history, parent-commit checks - enough to exercise the retry, no-empty-commit,
manifest-merge and deletion-mirroring logic for real.
"""

import json

import pytest
from botocore.exceptions import ClientError

import bitbucket_publisher
import bulk_exporter
import codecommit_publisher as cc
import event_router
import flow_exporter
from conftest import IID


def _err(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


class FakeCodeCommit:
    def __init__(self, exists=True):
        self.exists = exists
        self.commits = []  # [(commit_id, {path: bytes})]
        self.put_calls = []
        self.create_calls = []
        self.race_once = False

    def _head(self):
        return self.commits[-1][0] if self.commits else None

    def _files(self):
        return dict(self.commits[-1][1]) if self.commits else {}

    def get_branch(self, repositoryName, branchName):
        if not self.exists:
            raise _err("RepositoryDoesNotExistException")
        if not self.commits:
            raise _err("BranchDoesNotExistException")
        return {"branch": {"commitId": self._head()}}

    def get_file(self, repositoryName, commitSpecifier, filePath):
        files = next(f for c, f in self.commits if c == commitSpecifier)
        if filePath not in files:
            raise _err("FileDoesNotExistException")
        return {"fileContent": files[filePath]}

    def get_folder(self, repositoryName, commitSpecifier, folderPath):
        files = next(f for c, f in self.commits if c == commitSpecifier)
        under = [p for p in files if p.startswith(folderPath + "/")]
        if not under:
            raise _err("FolderDoesNotExistException")
        return {"files": [{"relativePath": p[len(folderPath) + 1 :], "absolutePath": p} for p in under]}

    def put_file(self, **kw):
        self.put_calls.append(kw)
        if self.race_once:
            self.race_once = False
            self.commits.append((f"c{len(self.commits) + 1}", {**self._files(), "other.json": b"x"}))
        if kw.get("parentCommitId") != self._head():
            raise _err("ParentCommitIdOutdatedException")
        files = self._files()
        if files.get(kw["filePath"]) == kw["fileContent"]:
            raise _err("SameFileContentException")
        files[kw["filePath"]] = kw["fileContent"]
        cid = f"c{len(self.commits) + 1}"
        self.commits.append((cid, files))
        return {"commitId": cid}

    def create_commit(self, **kw):
        self.create_calls.append(kw)
        if kw["parentCommitId"] != self._head():
            raise _err("ParentCommitIdOutdatedException")
        files = self._files()
        for item in kw["deleteFiles"]:
            files.pop(item["filePath"])
        cid = f"c{len(self.commits) + 1}"
        self.commits.append((cid, files))
        return {"commitId": cid}

    def stored(self, path):
        return json.loads(self.commits[-1][1][path])


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("CODECOMMIT_REPOSITORY", "flows")
    monkeypatch.setenv("CODECOMMIT_BRANCH", "main")
    monkeypatch.delenv("CODECOMMIT_PUSH_ENABLED", raising=False)
    monkeypatch.delenv("MIRROR_DELETIONS", raising=False)
    monkeypatch.setattr(cc.time, "sleep", lambda *_: None)


@pytest.fixture
def repo(monkeypatch):
    fake = FakeCodeCommit()
    monkeypatch.setattr(cc, "_client", fake)
    return fake


def payload(name="My Flow", ctype="CONTACT_FLOW", **extra):
    doc = {
        "resource_name": name,
        "contact_flow_type": ctype,
        "description": "d",
        "content": {"Version": "2019-10-30", "Actions": []},
    }
    doc.update(extra)
    return doc


# ---------------------------------------------------------------- single resource
def test_layout_and_document_match_the_bitbucket_publisher(repo):
    r = cc.push_to_codecommit("contact_flow", "My Flow/v2", payload("My Flow/v2", "AGENT_HOLD"), IID, "dev01")
    assert r["success"] and r["changed"] and r["path"] == "contact-flows/My_Flow-v2.json"
    doc = repo.stored("contact-flows/My_Flow-v2.json")
    assert doc["type"] == "AGENT_HOLD"
    assert doc == bitbucket_publisher._extract_flow_content("contact_flow", payload("My Flow/v2", "AGENT_HOLD"))
    assert doc["schema_version"] == 2 and doc["status"] == "PUBLISHED" and doc["references"] == {}
    # modules and views land in their own folders with the specific type
    cc.push_to_codecommit("contact_flow_module", "M", payload("M", module_settings="{}"), IID, "dev01")
    cc.push_to_codecommit("view", "V", payload("V"), IID, "dev01")
    assert repo.stored("contact-flow-modules/M.json")["type"] == "CONTACT_FLOW_MODULE"
    assert repo.stored("contact-flow-modules/M.json")["module_settings"] == "{}"
    assert repo.stored("views/V.json")["type"] == "VIEW"


def test_first_commit_to_an_empty_repository_has_no_parent(repo):
    cc.push_to_codecommit("contact_flow", "F", payload("F"), IID, "dev01")
    assert "parentCommitId" not in repo.put_calls[0]
    assert repo.put_calls[0]["commitMessage"] == f"export(contact_flow): F [dev01/{IID}]"


def test_single_export_commit_records_author_and_event_trailers(repo):
    audited = payload("F", changed_by="arn:aws:iam::123456789012:user/jane", source_event_id="e-1")
    cc.push_to_codecommit("contact_flow", "F", audited, IID, "dev01")
    assert repo.put_calls[0]["commitMessage"] == (
        f"export(contact_flow): F [dev01/{IID}]\n\nChanged-by: arn:aws:iam::123456789012:user/jane\nEvent-id: e-1"
    )


def test_identical_content_makes_no_new_commit(repo):
    cc.push_to_codecommit("contact_flow", "F", payload("F"), IID, "dev01")
    r = cc.push_to_codecommit("contact_flow", "F", payload("F"), IID, "dev01")
    assert r["success"] and r["changed"] is False and len(repo.commits) == 1


def test_changed_content_commits_on_top_of_head(repo):
    cc.push_to_codecommit("contact_flow", "F", payload("F"), IID, "dev01")
    r = cc.push_to_codecommit("contact_flow", "F", payload("F", content={"Actions": [1]}), IID, "dev01")
    assert r["changed"] and repo.put_calls[-1]["parentCommitId"] == "c1" and len(repo.commits) == 2


def test_retries_when_another_writer_moves_the_branch(repo):
    cc.push_to_codecommit("contact_flow", "A", payload("A"), IID, "dev01")
    repo.race_once = True
    r = cc.push_to_codecommit("contact_flow", "B", payload("B"), IID, "dev01")
    assert r["success"] and r["changed"]
    assert {"contact-flows/B.json", "other.json"} <= set(repo.commits[-1][1])


def test_author_comes_from_the_same_setting_style_as_bitbucket(repo, monkeypatch):
    monkeypatch.setenv("CODECOMMIT_GIT_AUTHOR", "Flow Bot <bot@example.com>")
    cc.push_to_codecommit("contact_flow", "F", payload("F"), IID, "dev01")
    assert (repo.put_calls[0]["name"], repo.put_calls[0]["email"]) == ("Flow Bot", "bot@example.com")


def test_disabled_or_unconfigured_is_a_skip_not_an_error(monkeypatch):
    monkeypatch.setenv("CODECOMMIT_PUSH_ENABLED", "false")
    assert cc.push_to_codecommit("contact_flow", "F", payload(), IID, "e") == {
        "success": False,
        "skipped": True,
        "reason": "push_disabled",
    }
    monkeypatch.delenv("CODECOMMIT_PUSH_ENABLED")
    monkeypatch.delenv("CODECOMMIT_REPOSITORY")
    assert cc.push_to_codecommit("contact_flow", "F", payload(), IID, "e")["reason"] == "not_configured"


def test_missing_repository_and_bad_type_never_raise(repo):
    repo.exists = False
    r = cc.push_to_codecommit("contact_flow", "F", payload(), IID, "dev01")
    assert r["success"] is False and r["error_type"] == "codecommit_config"
    repo.exists = True
    r = cc.push_to_codecommit("queue", "F", payload(), IID, "dev01")
    assert r["success"] is False and r["error_type"] == "codecommit_error"


# ---------------------------------------------------------------- manifest
def _entries(rtype, *names):
    return [{"resource_type": rtype, "resource_name": n, "resource_id": f"id-{n}"} for n in names]


def test_manifest_merges_per_type_and_skips_unchanged_runs(repo):
    cc.push_manifest_to_codecommit(_entries("contact_flow", "B", "A"), "dev01", IID, "t1")
    cc.push_manifest_to_codecommit(_entries("contact_flow_module", "M"), "dev01", IID, "t2")
    manifest = repo.stored("manifest.json")
    assert manifest["counts"] == {"contact_flow": 2, "contact_flow_module": 1}
    assert [e["resource_name"] for e in manifest["resources"]["contact_flow"]] == ["A", "B"]  # sorted
    assert manifest["resources"]["contact_flow"][0]["file"] == "contact-flows/A.json"
    commits = len(repo.commits)
    again = cc.push_manifest_to_codecommit(_entries("contact_flow_module", "M"), "dev01", IID, "t3")
    assert again["changed"] is False and len(repo.commits) == commits  # same inventory, new timestamp: no commit


# ---------------------------------------------------------------- deletion mirroring
def _seed(repo, names, folder="contact-flows"):
    for n in names:
        cc.push_to_codecommit("contact_flow", n, payload(n), IID, "dev01")


def test_stale_files_are_removed_and_kept_ones_stay(repo):
    _seed(repo, ["Keep", "Gone", "Failed Export"])
    r = cc.delete_stale_from_codecommit("contact_flow", ["Keep", "Failed Export"], "dev01", IID, "ts")
    assert r["success"] and r["deleted"] == ["contact-flows/Gone.json"]
    assert set(repo.commits[-1][1]) == {"contact-flows/Keep.json", "contact-flows/Failed_Export.json"}


def test_deletion_guards(repo, monkeypatch):
    _seed(repo, ["A"])
    assert cc.delete_stale_from_codecommit("contact_flow", [], "e", IID, "t")["reason"] == "empty_kept_list"
    assert "contact-flows/A.json" in repo.commits[-1][1]  # an empty listing never wipes the folder
    monkeypatch.setenv("MIRROR_DELETIONS", "false")
    assert cc.delete_stale_from_codecommit("contact_flow", ["Z"], "e", IID, "t")["reason"] == "mirror_deletions_disabled"
    assert cc.delete_stale_from_codecommit("queue", ["Z"], "e", IID, "t")["success"] is True  # gated first
    monkeypatch.delenv("MIRROR_DELETIONS")
    assert cc.delete_stale_from_codecommit("queue", ["Z"], "e", IID, "t")["reason"] == "unsupported_resource_type"


def test_only_the_named_folder_is_touched(repo):
    _seed(repo, ["F"])
    cc.push_to_codecommit("view", "V", payload("V"), IID, "dev01")
    cc.delete_stale_from_codecommit("contact_flow", ["Other"], "dev01", IID, "ts")
    assert "views/V.json" in repo.commits[-1][1]


def test_mirror_deletions_never_touch_releases_or_other_human_files(repo):
    _seed(repo, ["Keep", "Gone"])
    cc.push_manifest_to_codecommit(_entries("contact_flow", "Keep"), "dev01", IID, "t1")
    files = repo._files()
    files.update({"releases/R1.json": b"{}", "contact-flows/notes.txt": b"x", "contact-flows/sub/X.json": b"{}"})
    repo.commits.append(("c-human", files))
    for resource_type in ("contact_flow", "contact_flow_module", "view"):
        cc.delete_stale_from_codecommit(resource_type, ["Keep"], "dev01", IID, "ts")
    remaining = set(repo.commits[-1][1])
    assert {"releases/R1.json", "manifest.json", "contact-flows/notes.txt", "contact-flows/sub/X.json"} <= remaining
    assert "contact-flows/Gone.json" not in remaining and "contact-flows/Keep.json" in remaining


def test_mirror_deletions_ignore_listing_entries_outside_the_folder(repo, monkeypatch):
    _seed(repo, ["A"])
    files = repo._files()
    files["releases/R1.json"] = b"{}"
    repo.commits.append(("c-human", files))
    forged = [
        {"relativePath": "../releases/R1.json", "absolutePath": "releases/R1.json"},
        {"relativePath": "R1.json", "absolutePath": "releases/R1.json"},
        {"relativePath": "A.json", "absolutePath": "contact-flows/A.json"},
    ]
    monkeypatch.setattr(repo, "get_folder", lambda **kw: {"files": forged})
    result = cc.delete_stale_from_codecommit("contact_flow", ["Other"], "dev01", IID, "ts")
    assert result["deleted"] == ["contact-flows/A.json"]
    assert "releases/R1.json" in repo.commits[-1][1]


def test_large_prunes_are_batched_under_the_api_limit(repo, monkeypatch):
    monkeypatch.setattr(cc, "_DELETE_BATCH", 2)
    _seed(repo, ["A", "B", "C", "D", "E"])
    r = cc.delete_stale_from_codecommit("contact_flow", ["A"], "dev01", IID, "ts")
    assert len(r["deleted"]) == 4 and [len(c["deleteFiles"]) for c in repo.create_calls] == [2, 2]


# ---------------------------------------------------------------- wiring into the exporter
def test_bulk_manifest_goes_to_every_configured_target(monkeypatch):
    seen = {}
    monkeypatch.setattr(bulk_exporter, "push_manifest_to_bitbucket", lambda *a: {"success": True, "who": "bb"})
    monkeypatch.setattr(
        bulk_exporter, "push_manifest_to_codecommit", lambda *a: seen.setdefault("cc", a) and {"success": True}
    )
    result = bulk_exporter._push_manifests([{"resource_name": "x"}], "dev01", IID, "ts")
    assert result["who"] == "bb" and result["codecommit"] == {"success": True} and seen["cc"][1:] == ("dev01", IID, "ts")


def test_a_failing_target_never_blocks_the_other(monkeypatch):
    monkeypatch.setattr(bulk_exporter, "push_manifest_to_bitbucket", lambda *a: {"success": False, "error": "bb down"})
    monkeypatch.setattr(bulk_exporter, "push_manifest_to_codecommit", lambda *a: {"success": True, "changed": True})
    assert bulk_exporter._push_manifests([], "e", IID, "t")["codecommit"]["success"] is True


def test_mirror_deletions_runs_for_both_targets_even_if_one_raises(monkeypatch):
    calls = []
    import bitbucket_publisher

    def boom(*a):
        calls.append("bb")
        raise RuntimeError("bitbucket down")

    monkeypatch.setattr(bitbucket_publisher, "delete_stale_from_bitbucket", boom)
    monkeypatch.setattr(cc, "delete_stale_from_codecommit", lambda *a: calls.append("cc") or {"success": True, "deleted": []})
    event_router._maybe_mirror_deletions("contact_flow", ["A"], "dev01", IID, "ts")
    assert calls == ["bb", "cc"]


def test_single_export_result_reports_the_codecommit_outcome(monkeypatch):
    monkeypatch.setattr(flow_exporter, "push_to_codecommit", lambda *a: {"success": True, "changed": True, "commit": "c1"})
    monkeypatch.setattr(flow_exporter, "push_to_bitbucket", lambda *a: {"success": False, "skipped": True, "reason": "x"})
    out = flow_exporter._push_to_codecommit_logged("contact_flow", "F", payload("F"), IID, "dev01")
    assert out["commit"] == "c1"
