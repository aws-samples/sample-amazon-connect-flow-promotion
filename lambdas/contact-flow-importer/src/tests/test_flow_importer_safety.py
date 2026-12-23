# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_flow_importer_safety.py - What a promotion run may and may not change in the target

Covers the run interface ``event_handlers`` drives: unchanged detection,
version before update, the journal and ``rollback_changes``, the read-only
``plan_documents`` and ``publish_release`` - all against ``FakeConnect``.

Regressions locked down:
* A partial promotion left live flows transferring into stubs: updates had no
  snapshot and nothing could be put back. Pre-existing resources are now
  journaled and restored newest-first; resources created by the run are not.
* Every run re-published identical content (a new flow version per run);
  equal content is now ``unchanged`` with no write at all.
* Approvers could not see what would change, and unresolved references were
  found only during the write; the plan reports both without writing.
"""

import copy
import json
import os
import sys
from unittest.mock import ANY

import pytest
from botocore.exceptions import ClientError

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import flow_importer  # noqa: E402
from test_mapping_resolver import (  # noqa: E402,F401  (fixtures are used by name)
    PH,
    _action,
    _doc,
    _env,
    _flow,
    _transfer_flow,
    connect,
    fake,
    resolver,
    wired,
)
from utils.errors import ImportError as FlowImportError  # noqa: E402

_FIXTURES = (_env, connect, fake, resolver, wired)  # imported for pytest; _env is autouse
_WRITE_PREFIXES = (
    "create_",
    "update_",
    "delete_",
    "batch_create",
    "batch_update",
    "batch_put",
    "put_",
    "associate_",
    "disassociate_",
    "tag_",
)


def _writes(fake_connect):
    return [name for name, _ in fake_connect.calls if name.startswith(_WRITE_PREFIXES)]


def _queue_flow(queue="Support"):
    return _flow(
        [
            _action("a0", "UpdateContactTargetQueue", {"QueueId": PH("queue", queue)}, "a1"),
            _action("a1", "DisconnectParticipant", {}),
        ]
    )


def _disconnect_flow(identifier="x"):
    return _flow([_action(identifier, "DisconnectParticipant", {})])


def _resolver_state(r):
    return {k: copy.deepcopy(v) for k, v in vars(r).items() if k not in ("connect", "s3_client")}


# ============================================================================ unchanged detection
def test_unchanged_flow_is_not_updated_versioned_journaled_or_pushed(wired, fake, monkeypatch):
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    pushed = []
    monkeypatch.setattr(flow_importer, "_push_to_git", lambda d, r: pushed.append(d["resource_name"]) or {})
    assert flow_importer._import_document(_doc("Main", _queue_flow()))["status"] == "created"
    flow_importer.begin_run("CHG1", journal=True)
    fake.calls.clear()
    pushed.clear()
    result = flow_importer._import_document(_doc("Main", _queue_flow()))
    assert result["status"] == "unchanged" and result["created_this_run"] is False
    assert _writes(fake) == [] and flow_importer.journal_size() == 0 and pushed == []
    assert fake.calls_to("describe_contact_flow")
    # Same content but only SAVED in the target: the update publishes it, so it is not "unchanged".
    fake.flow_named("Main")["Status"] = "SAVED"
    assert flow_importer._import_document(_doc("Main", _queue_flow()))["status"] == "updated"


def test_unchanged_module_and_view_and_a_settings_change_is_an_update(wired, fake):
    def module_doc(settings=json.dumps({"InputParameters": [{"Name": "pin"}]})):
        content = _flow([_action("e", "EndFlowModuleExecution", {})])
        return _doc("MOD", content, "contact_flow_module", module_settings=settings, description="Auth module")

    def view_doc():
        return _doc("V", {"Template": {"Body": PH("queue", "Support")}, "Actions": ["Submit"]}, "view")

    assert [flow_importer._import_document(make())["status"] for make in (module_doc, view_doc)] == ["created"] * 2
    flow_importer.begin_run()
    fake.calls.clear()
    assert [flow_importer._import_document(make())["status"] for make in (module_doc, view_doc)] == ["unchanged"] * 2
    assert _writes(fake) == []
    changed = module_doc(json.dumps({"InputParameters": [{"Name": "pin2"}]}))
    assert flow_importer._import_document(changed)["status"] == "updated"


# ============================================================================ journal
def test_journal_records_only_resources_that_existed_before_the_run(wired, fake):
    original = _disconnect_flow()
    existing = fake.add_flow("Existing", "CONTACT_FLOW", json.dumps(original))
    flow_importer.begin_run("CHG2", journal=True)
    new_doc = _doc("New", _disconnect_flow("n"))
    assert flow_importer._ensure_stub(new_doc)["status"] == "stub_created"
    rows = [flow_importer._import_document(d) for d in (new_doc, _doc("Existing", _transfer_flow("New")))]
    assert [(r["resource_name"], r["status"], r["created_this_run"]) for r in rows] == [
        ("New", "updated", True),
        ("Existing", "updated", False),
    ]
    assert flow_importer.journal_size() == 1
    entry = flow_importer._JOURNAL[0]
    assert entry["resource_name"] == "Existing" and entry["content"] == original
    assert entry["previous_version"] == 1 and rows[1]["previous_version"] == 1 and "previous_version" not in rows[0]
    # Only the pre-existing flow was versioned; the stub has nothing worth keeping.
    assert [c["ContactFlowId"] for c in fake.calls_to("create_contact_flow_version")] == [existing["Id"]]
    # A second overwrite in the same run keeps the first (pre-run) snapshot.
    flow_importer._import_document(_doc("Existing", _disconnect_flow("y")))
    assert flow_importer.journal_size() == 1 and flow_importer._JOURNAL[0]["content"] == original
    # Without the journal nothing is recorded, but the version is still created.
    flow_importer.begin_run("CHG3", journal=False)
    assert flow_importer._import_document(_doc("Existing", _disconnect_flow("z")))["previous_version"] == 3
    assert flow_importer.journal_size() == 0


def test_rollback_restores_flows_modules_and_views_newest_first(wired, fake):
    flow_before = _disconnect_flow()
    flow = fake.add_flow("F", "CONTACT_FLOW", json.dumps(flow_before))
    module = fake.add_module("MOD", settings=json.dumps({"InputParameters": [{"Name": "old"}]}))
    module.update(Content=json.dumps(_flow([_action("e0", "EndFlowModuleExecution", {})])), Description="old text")
    view = fake.add_view("V")
    view.update(Content={"Template": json.dumps({"Old": 1}), "Actions": ["Back"]}, Status="PUBLISHED")
    module_before = (json.loads(module["Content"]), module["Settings"])
    view_before = copy.deepcopy(view["Content"])
    flow_importer.begin_run("CHG4", journal=True)
    documents = [
        _doc(
            "MOD",
            _flow([_action("e1", "EndFlowModuleExecution", {})]),
            "contact_flow_module",
            module_settings=json.dumps({"InputParameters": [{"Name": "new"}]}),
            description="new text",
        ),
        _doc("V", {"Template": {"New": PH("queue", "Support")}, "Actions": ["Submit"]}, "view"),
        _doc("F", _queue_flow()),
    ]
    assert [flow_importer._import_document(d)["status"] for d in documents] == ["updated"] * 3
    assert flow_importer.journal_size() == 3 and module["Description"] == "new text"
    fake.calls.clear()
    rows = flow_importer.rollback_changes()
    assert [(r["resource_name"], r["status"]) for r in rows] == [
        ("F", "restored"),
        ("V", "restored"),
        ("MOD", "restored"),
    ]
    assert all(r["previous_version"] == 1 for r in rows)
    assert json.loads(flow["Content"]) == flow_before
    assert (json.loads(module["Content"]), module["Settings"]) == module_before and module["Description"] == "old text"
    assert view["Content"] == view_before and view["Status"] == "PUBLISHED"
    assert _writes(fake) == [
        "update_contact_flow_content",
        "update_view_content",
        "update_contact_flow_module_content",
        "update_contact_flow_module_metadata",
    ]
    assert flow_importer.journal_size() == 0


def test_rollback_reports_restore_failed_without_raising_and_keeps_going(wired, fake, monkeypatch, caplog):
    for name in ("A", "B"):
        fake.add_flow(name, "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    flow_importer.begin_run("CHG5", journal=True)
    for name in ("A", "B"):
        flow_importer._import_document(_doc(name, _queue_flow()))
    fake.fail_on["update_contact_flow_content"] = {"B"}
    rows = flow_importer.rollback_changes()
    assert {r["resource_name"]: r["status"] for r in rows} == {"A": "restored", "B": "restore_failed"}
    assert "AccessDeniedException" in next(r["error"] for r in rows if r["status"] == "restore_failed")
    assert "ROLLBACK FAILED for contact_flow B" in caplog.text and "version 1 holds its previous content" in caplog.text
    assert flow_importer.journal_size() == 1  # the failed entry stays for a retry
    fake.fail_on.clear()
    assert [(r["resource_name"], r["status"]) for r in flow_importer.rollback_changes()] == [("B", "restored")]
    assert flow_importer.journal_size() == 0
    # A draft-only (SAVED) resource is restored as published content, and the row says so.
    fake.flow_named("A")["Status"] = "SAVED"
    flow_importer._import_document(_doc("A", _disconnect_flow("s")))
    (saved_row,) = flow_importer.rollback_changes()
    assert saved_row["status"] == "restored" and "was unpublished (SAVED) before the run" in saved_row["note"]
    # Clients gone (never expected in a run): still no exception, every entry reported.
    flow_importer._import_document(_doc("A", _disconnect_flow("q")))
    monkeypatch.setattr(flow_importer, "_CONNECT_CLIENT", None)
    assert [r["status"] for r in flow_importer.rollback_changes()] == ["restore_failed"]


# ============================================================================ version before update
def test_version_before_update_is_best_effort_and_can_be_disabled(wired, fake, monkeypatch, caplog):
    fake.add_flow("F", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    flow_importer.begin_run("CHG 6/<bad>", journal=True)
    fake.fail_on["create_contact_flow_version"] = {"*"}
    result = flow_importer._import_document(_doc("F", _queue_flow()))
    assert result["status"] == "updated" and "previous_version" not in result
    assert "version before update not created" in caplog.text
    assert flow_importer._JOURNAL[0]["previous_version"] is None
    # Characters CreateViewVersion rejects are replaced in every version description.
    assert fake.calls_to("create_contact_flow_version")[0]["Description"] == "Before promotion CHG 6/-bad-"
    monkeypatch.setenv("CREATE_VERSION_BEFORE_UPDATE", "false")
    fake.calls.clear()
    assert flow_importer._import_document(_doc("F", _disconnect_flow("z")))["status"] == "updated"
    assert fake.calls_to("create_contact_flow_version") == []


def test_overwrite_refused_when_previous_state_cannot_be_read_for_rollback(wired, fake, caplog):
    fake.add_flow("F", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    fake.fail_on["describe_contact_flow"] = {"F"}
    flow_importer.begin_run("CHG7", journal=True)
    with pytest.raises(FlowImportError, match="not overwritten"):
        flow_importer._import_document(_doc("F", _queue_flow()))
    assert fake.calls_to("update_contact_flow_content") == [] and flow_importer.journal_size() == 0
    flow_importer.begin_run("CHG7", journal=False)
    assert flow_importer._import_document(_doc("F", _queue_flow()))["status"] == "updated"
    assert "updating without the unchanged check" in caplog.text


# ============================================================================ plan
def test_plan_is_read_only_and_leaves_resolver_state_unchanged(wired, fake, resolver, monkeypatch):
    fake.add_flow("A", "CONTACT_FLOW", json.dumps(_flow([_action("old", "DisconnectParticipant", {})])))
    main = _flow(
        [
            _action("t", "TransferToFlow", {"ContactFlowId": PH("contact_flow", "B")}, "m"),
            _action("m", "InvokeFlowModule", {"FlowModuleId": PH("contact_flow_module", "MOD")}, "q"),
            _action("q", "UpdateContactTargetQueue", {"QueueId": PH("queue", "Support")}, "d"),
            _action("d", "DisconnectParticipant", {}),
        ]
    )
    documents = [
        _doc("A", main),
        _doc("B", _transfer_flow("A")),
        _doc("MOD", _flow([_action("e", "EndFlowModuleExecution", {})]), "contact_flow_module"),
        _doc("V", {"Template": {"Q": PH("queue", "Support")}, "Actions": ["Submit"]}, "view"),
        _doc("C", _queue_flow("Ghost")),
    ]
    ordered, _info = flow_importer._order_for_import(documents)
    mapping_writes = []
    monkeypatch.setattr(resolver, "_write_mapping", lambda *a: mapping_writes.append(a) or True)
    before = _resolver_state(resolver)
    fake.calls.clear()
    rows = {r["resource_name"]: r for r in flow_importer.plan_documents(ordered)}
    assert _writes(fake) == [] and mapping_writes == [] and wired.written == {}
    assert _resolver_state(resolver) == before  # no synthetic ARN left registered
    assert {n: (r["status"], r["action"]) for n, r in rows.items()} == {
        "A": ("planned", "update"),
        "B": ("planned", "create"),
        "MOD": ("planned", "create"),
        "V": ("planned", "create"),
        "C": ("failed", "create"),
    }
    assert rows["C"]["unresolved"] == [{"token": "queue", "key": "Ghost", "reason": ANY}]
    assert all(rows[n]["unresolved"] == [] for n in ("A", "B", "MOD", "V"))  # set members count as resolvable
    assert rows["A"]["changes"] == {
        "actions_added": ["d", "m", "q", "t"],
        "actions_removed": ["old"],
        "actions_changed": [],
    }
    assert rows["A"]["id"] == fake.flow_named("A")["Id"] and rows["B"]["changes"] is None
    # The real import right after the plan resolves the real resources, never a synthetic one.
    importable = [d for d in ordered if d["resource_name"] != "C"]
    for document in importable:
        flow_importer._ensure_stub(document)
    assert all(flow_importer._import_document(d)["status"] in ("created", "updated") for d in importable)
    stored = json.loads(fake.flow_named("A")["Content"])
    assert stored["Actions"][0]["Parameters"]["ContactFlowId"] == fake.flow_named("B")["Arn"]
    module_id = next(m["Id"] for m in fake.modules.values() if m["Name"] == "MOD")
    assert stored["Actions"][1]["Parameters"]["FlowModuleId"] == module_id + ":$LATEST"


def test_plan_reports_unchanged_view_changes_and_unplannable_documents(wired, fake):
    flow_importer._import_document(_doc("Main", _queue_flow()))
    flow_importer._import_document(_doc("V", {"Template": {"Q": 1}, "Actions": ["Submit"]}, "view"))
    flow_importer.begin_run()
    rows = flow_importer.plan_documents(
        [
            _doc("Main", _queue_flow()),
            _doc("V", {"Template": {"Q": 2}, "Actions": ["Submit", "Cancel"]}, "view"),
            _doc("Wrong", _flow([_action("e", "EndFlowModuleExecution", {})])),
        ]
    )
    assert (rows[0]["status"], rows[0]["action"]) == ("planned", "unchanged")
    assert rows[0]["changes"] == {"actions_added": [], "actions_removed": [], "actions_changed": []}
    assert rows[1]["action"] == "update" and rows[1]["changes"] == {
        "actions_added": ["Cancel"],
        "actions_removed": [],
        "actions_changed": [],
        "template_changed": True,
    }
    assert rows[2]["status"] == "failed" and "wrong folder" in rows[2]["error"]


# ============================================================================ release alias
def _released(rows):
    return [(r["resource_name"], r["status"], r["version"], r.get("previous_version")) for r in rows]


def test_publish_release_versions_and_moves_aliases(wired, fake):
    flow = fake.add_flow("F", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    module = fake.add_module("MOD")
    view = fake.add_view("V")
    flow_importer.begin_run("CHG10")
    results = [
        {"resource_type": "contact_flow", "resource_name": "F", "id": flow["Id"], "status": "updated"},
        {"resource_type": "contact_flow_module", "resource_name": "MOD", "id": module["Id"], "status": "unchanged"},
        {"resource_type": "view", "resource_name": "V", "id": view["Id"], "status": "updated"},
        {"resource_type": "contact_flow", "resource_name": "X", "id": "x", "status": "failed"},
    ]
    assert _released(flow_importer.publish_release("prod", results)) == [
        ("F", "released", 1, None),
        ("MOD", "released", 1, None),
    ]
    assert _released(flow_importer.publish_release("prod", results)) == [
        ("F", "released", 2, 1),
        ("MOD", "released", 2, 1),
    ]
    assert [a["Version"] for a in fake.aliases[flow["Id"]].values()] == [2]  # moved, not duplicated
    assert fake.calls_to("create_contact_flow_version")[-1]["Description"] == "Release prod CHG10"
    assert flow_importer.publish_release("", results) == [] and flow_importer.publish_release("prod", []) == []


def test_publish_release_reverts_every_alias_it_moved_on_failure(wired, fake):
    first = fake.add_flow("First", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    second = fake.add_module("Second")
    third = fake.add_flow("Third", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    fourth = fake.add_flow("Fourth", "CONTACT_FLOW", json.dumps(_disconnect_flow()))
    fake.versions[first["Id"]] = ["v1"]
    fake.aliases[first["Id"]] = {"al1": {"AliasId": "al1", "AliasName": "prod", "Version": 1, "Arn": "alias/al1"}}
    fake.fail_on["create_contact_flow_version"] = {"Third"}
    results = [
        {"resource_type": "contact_flow", "resource_name": "First", "id": first["Id"], "status": "updated"},
        {"resource_type": "contact_flow_module", "resource_name": "Second", "id": second["Id"], "status": "created"},
        {"resource_type": "contact_flow", "resource_name": "Third", "id": third["Id"], "status": "updated"},
        {"resource_type": "contact_flow", "resource_name": "Fourth", "id": fourth["Id"], "status": "updated"},
    ]
    rows = {r["resource_name"]: r for r in flow_importer.publish_release("prod", results)}
    assert {n: r["status"] for n, r in rows.items()} == {
        "First": "release_reverted",
        "Second": "release_reverted",
        "Third": "release_failed",
        "Fourth": "release_failed",
    }
    assert fake.aliases[first["Id"]]["al1"]["Version"] == 1  # moved back
    # Created by this call: kept (nothing references it yet), never deleted.
    assert [a["Version"] for a in fake.aliases[second["Id"]].values()] == [1]
    assert "kept" in rows["Second"]["note"] and not [c for c in fake.calls if c[0].startswith("delete_")]
    assert "AccessDeniedException" in rows["Third"]["error"]
    assert rows["Fourth"]["error"] == "not attempted: release stopped after contact_flow Third failed"
    assert fake.calls_to("list_contact_flow_aliases") and fourth["Id"] not in fake.versions
    # A revert that fails is reported on its row; the other reverts still run.
    # Only moving First's alias BACK to version 1 fails; moving it forward works.
    fake.aliases = {first["Id"]: {"al1": {"AliasId": "al1", "AliasName": "prod", "Version": 1, "Arn": "alias/al1"}}}
    move_forward = fake.update_contact_flow_alias

    def failing_revert(**kw):
        if kw["ContactFlowVersion"] == 1:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "UpdateContactFlowAlias")
        return move_forward(**kw)

    fake.update_contact_flow_alias = failing_revert
    rows = {r["resource_name"]: r for r in flow_importer.publish_release("prod", results)}
    assert rows["First"]["status"] == "release_failed" and rows["First"]["error"].startswith("revert failed:")
    assert rows["Second"]["status"] == "release_reverted"


def test_publish_release_rejects_an_invalid_alias_name_without_calls(wired, fake):
    flow = fake.add_flow("F")
    results = [{"resource_type": "contact_flow", "resource_name": "F", "id": flow["Id"], "status": "updated"}]
    fake.calls.clear()
    rows = flow_importer.publish_release("not valid!", results)
    assert [(r["status"], r["error"]) for r in rows] == [("release_failed", "invalid alias name 'not valid!'")]
    assert fake.calls == []
