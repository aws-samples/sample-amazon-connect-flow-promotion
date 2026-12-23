# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_event_handlers.py — Invocation contract and run orchestration

End-to-end through ``lambda_handler.handler`` with moto S3 and ``FakeConnect``.
The ``flow_importer`` run interface (``begin_run``, ``journal_size``,
``plan_documents``, ``rollback_changes``, ``publish_release``) is replaced per
test, so these tests pin what the orchestration does with whatever the
importer core returns.

Covered: request validation (bucket, keys, flow_prefix, mode, booleans,
change_id, source_env), the unpublished guard, plan mode, preflight, the
rollback journal and time reserve, result-row rewriting after a rollback,
the release alias, archiving (never after a rollback, never in plan mode,
never under the plan prefix, older versions only), EMF metrics, SNS
summaries, S3-event filtering and status codes.
"""

import json
import os
import sys
import time

import pytest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import flow_importer  # noqa: E402
import lambda_handler  # noqa: E402
import sns_notifier  # noqa: E402
from test_lambda_handler import BUCKET, _key, _keys, _payload, _put, _s3_event, aws, fake  # noqa: E402,F401
from test_mapping_resolver import _env  # noqa: E402,F401  (autouse: baseline env per test)

_FIXTURES = (_env, aws, fake)  # imported for pytest: baseline env, moto bucket, FakeConnect

PLAN_KEY = "plans/run-1/connect-exports/contact-flows/dev01/A_20261029T031834Z.json"


class Spy:
    """Records calls of a replaced ``flow_importer`` function and returns a canned value."""

    def __init__(self, result=None, side_effect=None):
        self.calls = []
        self.result = result
        self.side_effect = side_effect

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.side_effect is not None:
            return self.side_effect(*args, **kwargs)
        return self.result


def _plan_row(document, action="update", unresolved=None):
    return {
        "resource_type": document["resource_type"],
        "resource_name": document["resource_name"],
        "type": document["type"],
        "status": "planned",
        "action": action,
        "unresolved": unresolved or [],
        "warnings": [],
        "changes": None,
    }


def _raiser(exc):
    """Side effect that raises ``exc``."""

    def raise_(*_args, **_kwargs):
        raise exc

    return raise_


def _planner(actions=None, unresolved=None):
    """``plan_documents`` stand-in: ``actions`` / ``unresolved`` keyed by resource name."""

    def plan(documents):
        return [
            _plan_row(d, (actions or {}).get(d["resource_name"], "update"), (unresolved or {}).get(d["resource_name"]))
            for d in documents
        ]

    return Spy(side_effect=plan)


@pytest.fixture
def core(aws, monkeypatch):
    """Spies for the importer-core run interface (journal off, nothing to plan, roll back or release).

    ``ARCHIVE_AFTER_IMPORT`` is cleared so every test starts from the code default (off);
    archiving tests turn it on explicitly.
    """
    monkeypatch.delenv("ARCHIVE_AFTER_IMPORT", raising=False)
    spies = {
        "begin_run": Spy(),
        "journal_size": Spy(result=0),
        "plan_documents": _planner(),
        "rollback_changes": Spy(result=[]),
        "publish_release": Spy(result=[]),
    }
    for name, spy in spies.items():
        monkeypatch.setattr(flow_importer, name, spy)
    return spies


@pytest.fixture
def sns(monkeypatch):
    monkeypatch.setenv("SNS_NOTIFICATION_TOPIC_ARN", "arn:aws:sns:us-east-1:210987654321:imports")
    published = []
    monkeypatch.setattr(
        sns_notifier, "_SNS_CLIENT", type("C", (), {"publish": lambda self, **kw: published.append(kw)})()
    )
    return published


def _metrics(capsys):
    """EMF records printed during the test."""
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{"_aws"')]


def _writes(fake):
    return [name for name, _ in fake.calls if name.startswith(("create_", "update_"))]


def _statuses(body):
    return {r["resource_name"]: r["status"] for r in body["results"]}


# --------------------------------------------------------------------------- request validation
@pytest.mark.parametrize(
    "request_body, message",
    [
        ({"flow_names": ["A"], "bucket": "someone-elses-bucket"}, "bucket not allowed"),
        ({"flow_names": ["A"], "keys": [_key("A")]}, "cannot be combined"),
        ({"keys": ["connect-exports/contact-flows/dev01/A.txt"]}, "key not allowed"),
        ({"keys": ["connect-exports/../secrets/A.json"]}, "key not allowed"),
        ({"keys": ["archive/imported/A.json"]}, "key not allowed"),
        ({"keys": [42]}, "key not allowed"),
        ({"keys": {"a": 1}}, "keys must be a list"),
        ({"flow_names": ["A"], "flow_prefix": "archive/"}, "flow_prefix must start with"),
        ({"flow_names": ["A"], "mode": "destroy"}, "mode must be one of"),
        ({"flow_names": ["A"], "rollback_on_failure": "maybe"}, "rollback_on_failure must be a boolean"),
        ({"flow_names": ["A"], "change_id": "x" * 129}, "change_id must be at most"),
        ({"flow_names": ["A"], "change_id": "CHG1\nforged log line"}, "change_id must be at most"),
        ({"flow_names": ["A"], "source_env": "../prod"}, "source_env must be"),
        ({"flow_names": [""]}, "flow_names must be a list"),
        ({}, "flow_names or keys is required"),
    ],
)
def test_api_request_validation(aws, fake, core, request_body, message):
    response = lambda_handler.handler(request_body)
    body = response["body"]
    assert response["statusCode"] == 400 and message in body["error"]
    for key in ("imported", "unchanged", "failed", "skipped", "rolled_back", "results", "mode", "change_id"):
        assert key in body
    assert body["trigger"] == "api" and _writes(fake) == [] and core["begin_run"].calls == []


def test_batch_request_validation(aws, fake, core):
    for event, message in (
        ({"bucket": "other"}, "bucket not allowed"),
        ({"flow_prefix": "archive/imported/"}, "flow_prefix must start with"),
        ({"mode": "nope"}, "mode must be one of"),
        ({"max_passes": "many"}, "max_passes must be an integer"),
    ):
        response = lambda_handler.handler(dict(event, action="batch_import"))
        assert response["statusCode"] == 400 and message in response["body"]["error"]
        assert response["body"]["trigger"] == "batch"


def test_request_may_repeat_the_configured_bucket(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    response = lambda_handler.handler({"flow_names": ["A"], "bucket": BUCKET})
    assert response["statusCode"] == 200 and response["body"]["imported"] == 1


# --------------------------------------------------------------------------- body shape and counts
def test_apply_body_keys_and_unchanged_count(aws, fake, core, monkeypatch):
    for name in ("A", "B"):
        _put(aws, _key(name), _payload(name))
    real = flow_importer._import_document

    def import_document(document, pass_num=1, max_passes=1):
        if document["resource_name"] == "B":
            return flow_importer._result(document, "unchanged", pass_num=pass_num)
        return real(document, pass_num, max_passes)

    monkeypatch.setattr(flow_importer, "_import_document", import_document)
    response = lambda_handler.handler({"flow_names": ["A", "B"], "change_id": "CHG1"})
    body = response["body"]
    assert response["statusCode"] == 200
    counts = (body["imported"], body["unchanged"], body["failed"], body["skipped"], body["rolled_back"])
    assert counts == (1, 1, 0, 0, 0)
    for key in (
        "passes",
        "max_passes",
        "stopped_early",
        "time_budget_exhausted",
        "pending",
        "archived",
        "leftover_stubs",
        "order",
        "cycles",
        "resolution",
        "rollback",
        "rollback_results",
        "preflight",
        "release",
        "listing_truncated",
    ):
        assert key in body, key
    assert body["mode"] == "apply" and body["trigger"] == "api" and body["change_id"] == "CHG1"
    assert body["preflight"] == {"passed": True, "unresolved": []} and body["release"] is None
    assert body["rollback"] is False and body["pending"] == [] and body["listing_truncated"] is False


def test_404_when_no_requested_resource_exists(aws, fake, core):
    by_name = lambda_handler.handler({"flow_names": ["Nope"]})
    assert by_name["statusCode"] == 404 and by_name["body"]["results"][0]["reason"] == "no export found"
    by_key = lambda_handler.handler({"keys": [_key("Nope")]})
    assert by_key["statusCode"] == 404 and _statuses(by_key["body"]) == {_key("Nope"): "skipped"}
    assert by_key["body"]["results"][0]["reason"] == "no export found"


# --------------------------------------------------------------------------- keys input
def test_keys_import_exactly_those_objects_and_archive_only_older_versions(aws, fake, core, monkeypatch):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    for hour in ("09", "10", "11"):
        payload = _payload("A")
        payload["description"] = f"save {hour}"
        _put(aws, _key("A", f"20261029T{hour}0000Z"), payload)
    response = lambda_handler.handler({"keys": [_key("A", "20261029T100000Z")]})
    assert response["statusCode"] == 200 and response["body"]["archived"] == 1
    assert response["body"]["archived_superseded"] == 1
    remaining = [k for k in _keys(aws) if not k.startswith("archive/")]
    assert remaining == [_key("A", "20261029T110000Z")]  # the newer save is never touched


def test_plan_prefix_keys_are_read_but_never_archived(aws, fake, core, monkeypatch):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    _put(aws, PLAN_KEY, _payload("A"))
    response = lambda_handler.handler({"keys": [PLAN_KEY]})
    assert response["statusCode"] == 200 and response["body"]["imported"] == 1
    assert response["body"]["archived"] == 0 and _keys(aws) == [PLAN_KEY]


def test_archive_is_off_by_default(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    response = lambda_handler.handler({"action": "batch_import"})
    assert response["body"]["imported"] == 1 and response["body"]["archived"] == 0
    assert _keys(aws) == [_key("A")]


# --------------------------------------------------------------------------- unpublished guard
def _saved(name):
    payload = _payload(name)
    payload.update({"schema_version": 2, "status": "SAVED"})
    return payload


def test_unpublished_templates_are_skipped_unless_allowed(aws, fake, core, monkeypatch):
    _put(aws, _key("Draft"), _saved("Draft"))
    _put(aws, _key("Live"), _payload("Live"))
    for event in (
        {"flow_names": ["Draft", "Live"]},
        {"action": "batch_import"},
        {"flow_names": ["Draft"], "mode": "plan"},
    ):
        body = lambda_handler.handler(event)["body"]
        draft = next(r for r in body["results"] if r["resource_name"] == "Draft")
        assert draft["status"] == "skipped"
        assert draft["reason"] == (
            "unpublished in source (status SAVED); set IMPORT_UNPUBLISHED=true on the importer to allow"
        )
    assert "Draft" not in {f["Name"] for f in fake.flows.values()}
    monkeypatch.setenv("IMPORT_UNPUBLISHED", "true")
    response = lambda_handler.handler({"flow_names": ["Draft"]})
    assert response["statusCode"] == 200 and _statuses(response["body"]) == {"Draft": "updated"}


def test_request_cannot_switch_the_unpublished_guard_off(aws, fake, core):
    _put(aws, _key("Draft"), _saved("Draft"))
    event = {"flow_names": ["Draft"], "import_unpublished": True, "IMPORT_UNPUBLISHED": "true"}
    body = lambda_handler.handler(event)["body"]
    assert _statuses(body) == {"Draft": "skipped"}


# --------------------------------------------------------------------------- plan mode
def test_plan_mode_is_read_only(aws, fake, core, sns, monkeypatch, capsys):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    monkeypatch.setenv("RELEASE_ALIAS_NAME", "live")
    _put(aws, _key("A"), _payload("A", target="B"))
    _put(aws, _key("B"), _payload("B"))
    _put(aws, _key("C"), _payload("C"))
    core["plan_documents"].side_effect = _planner(
        actions={"A": "create", "B": "update", "C": "unchanged"},
        unresolved={"A": [{"token": "queue", "key": "Sales", "reason": "not found in target"}]},
    ).side_effect
    response = lambda_handler.handler({"flow_names": ["A", "B", "C"], "mode": "plan", "change_id": "CHG9"})
    body = response["body"]
    assert response["statusCode"] == 207 and body["mode"] == "plan" and body["change_id"] == "CHG9"
    assert body["plan"] == {"create": 1, "update": 1, "unchanged": 1, "unresolved": 1}
    assert _statuses(body) == {"A": "failed", "B": "planned", "C": "planned"}
    row_a = next(r for r in body["results"] if r["resource_name"] == "A")
    assert row_a["action"] == "create" and row_a["unresolved"][0]["key"] == "Sales" and row_a["key"] == _key("A")
    assert "queue:Sales" in row_a["error"]
    planned = [d["resource_name"] for d in core["plan_documents"].calls[0][0][0]]
    assert planned.index("B") < planned.index("A")  # dependency order
    assert _writes(fake) == [] and core["begin_run"].calls == [] and core["publish_release"].calls == []
    assert sorted(_keys(aws)) == sorted([_key("A"), _key("B"), _key("C")])  # nothing archived
    assert sns == [] and _metrics(capsys) == []


def test_plan_mode_clean_plan_is_200_and_plan_errors_fail_rows(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    response = lambda_handler.handler({"keys": [_key("A")], "mode": "plan"})
    assert response["statusCode"] == 200 and _statuses(response["body"]) == {"A": "planned"}
    core["plan_documents"].side_effect = _raiser(RuntimeError("Describe throttled"))
    response = lambda_handler.handler({"keys": [_key("A")], "mode": "plan"})
    assert response["statusCode"] == 207 and "plan failed" in response["body"]["results"][0]["error"]


def test_batch_plan_mode(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    response = lambda_handler.handler({"action": "batch_import", "mode": "plan"})
    assert response["statusCode"] == 200 and response["body"]["plan"]["update"] == 1 and _writes(fake) == []


# --------------------------------------------------------------------------- preflight
def test_preflight_failure_changes_nothing(aws, fake, core, sns, capsys, monkeypatch):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    _put(aws, _key("A"), _payload("A"))
    _put(aws, _key("B"), _payload("B"))
    core["plan_documents"].side_effect = _planner(
        unresolved={"A": [{"token": "queue", "key": "Sales", "reason": "not found in target"}]}
    ).side_effect
    response = lambda_handler.handler({"flow_names": ["A", "B"]})
    body = response["body"]
    assert response["statusCode"] == 207 and body["failed"] == 2 and body["imported"] == 0
    assert body["preflight"]["passed"] is False
    assert body["preflight"]["unresolved"] == [
        {
            "token": "queue",
            "key": "Sales",
            "reason": "not found in target",
            "resource_type": "contact_flow",
            "resource_name": "A",
        }
    ]
    errors = {r["resource_name"]: r["error"] for r in body["results"]}
    assert errors["A"] == "preflight: unresolved reference(s) ['queue:Sales']; nothing was changed"
    assert errors["B"] == "preflight: unresolved reference(s) ['A: queue:Sales']; nothing was changed"
    assert _writes(fake) == [] and body["passes"] == 0 and body["archived"] == 0
    assert sorted(_keys(aws)) == [_key("A"), _key("B")]
    assert "Preflight:   FAILED" in sns[0]["Message"]
    records = _metrics(capsys)
    assert len(records) == 1 and records[0]["ResourcesFailed"] == 2  # one record per invocation


def test_preflight_forced_dummies_and_disabled(aws, fake, core, monkeypatch):
    _put(aws, _key("A"), _payload("A"))
    core["plan_documents"].side_effect = _planner(unresolved={"A": [{"token": "queue", "key": "Sales"}]}).side_effect
    monkeypatch.setenv("FORCE_IMPORT_WITH_DUMMIES", "true")
    body = lambda_handler.handler({"flow_names": ["A"]})["body"]
    assert body["preflight"]["passed"] is True and body["preflight"]["unresolved"] and body["imported"] == 1
    monkeypatch.delenv("FORCE_IMPORT_WITH_DUMMIES")
    monkeypatch.setenv("PREFLIGHT", "false")
    calls = len(core["plan_documents"].calls)
    body = lambda_handler.handler({"flow_names": ["A"]})["body"]
    # The first run already imported A, so the second one finds identical content.
    assert body["preflight"] is None and body["unchanged"] == 1 and len(core["plan_documents"].calls) == calls


def test_preflight_error_changes_nothing_but_a_missing_planner_is_skipped(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    core["plan_documents"].side_effect = _raiser(RuntimeError("DescribeContactFlow throttled"))
    response = lambda_handler.handler({"flow_names": ["A"]})
    body = response["body"]
    assert response["statusCode"] == 207 and body["failed"] == 1 and _writes(fake) == []
    assert body["preflight"]["passed"] is False and "throttled" in body["preflight"]["error"]
    assert body["results"][0]["error"].startswith("preflight: could not run (RuntimeError: DescribeContactFlow")
    core["plan_documents"].side_effect = _raiser(NotImplementedError("plan_documents"))
    body = lambda_handler.handler({"flow_names": ["A"]})["body"]
    assert body["imported"] == 1 and body["preflight"] is None and "NotImplementedError" in body["preflight_error"]


def test_batch_and_s3_imports_never_preflight(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    lambda_handler.handler({"action": "batch_import"})
    lambda_handler.handler(_s3_event(_key("A")))
    assert core["plan_documents"].calls == []


# --------------------------------------------------------------------------- rollback
def _rollback_fixture(aws, fake):
    """Existing + Bad exist in the target; New does not. Bad's update fails."""
    fake.add_flow("Existing", "CONTACT_FLOW")
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    for name in ("Existing", "Bad", "New"):
        _put(aws, _key(name), _payload(name))


def test_failed_api_import_rolls_back_and_rewrites_rows(aws, fake, core, sns, capsys, monkeypatch):
    monkeypatch.setenv("ARCHIVE_AFTER_IMPORT", "true")
    monkeypatch.setenv("RELEASE_ALIAS_NAME", "live")
    _rollback_fixture(aws, fake)
    existing_id = fake.flow_named("Existing")["Id"]
    restored = [{"resource_type": "contact_flow", "resource_name": "Existing", "id": existing_id, "status": "restored"}]
    core["rollback_changes"].result = restored
    response = lambda_handler.handler({"flow_names": ["Existing", "Bad", "New"], "change_id": "CHG7"})
    body = response["body"]
    assert core["begin_run"].calls == [(("CHG7",), {"journal": True})]
    assert len(core["rollback_changes"].calls) == 1
    assert response["statusCode"] == 207 and body["rollback"] is True and body["rollback_results"] == restored
    assert _statuses(body) == {"Existing": "rolled_back", "Bad": "failed", "New": "updated"}
    rows = {r["resource_name"]: r for r in body["results"]}
    assert rows["Existing"]["rolled_back_from"] == "updated"
    assert rows["New"]["note"] == "kept: created by this run; restored resources no longer reference it"
    assert (body["imported"], body["failed"], body["rolled_back"]) == (1, 1, 1)
    assert body["archived"] == 0 and not any(k.startswith("archive/") for k in _keys(aws))  # no archive after rollback
    assert core["publish_release"].calls == [] and body["release"] is None
    assert "[Connect Import ROLLED BACK]" in sns[0]["Subject"] and "Rolled back (1)" in sns[0]["Message"]
    assert _metrics(capsys)[0]["ResourcesRolledBack"] == 1


def test_restore_failure_is_recorded_on_the_row(aws, fake, core, sns):
    _rollback_fixture(aws, fake)
    core["rollback_changes"].result = [
        {"resource_type": "contact_flow", "resource_name": "Existing", "status": "restore_failed", "error": "boom"}
    ]
    body = lambda_handler.handler({"flow_names": ["Existing", "Bad"]})["body"]
    row = next(r for r in body["results"] if r["resource_name"] == "Existing")
    assert row["status"] == "updated" and row["rollback_error"] == "boom"  # matched by name: the row has no id
    assert "Restore failed (1)" in sns[0]["Message"] and "restore failed: boom" in sns[0]["Message"]


def test_rollback_rows_match_by_id_across_flow_types(aws, fake, core):
    """A restored AGENT_HOLD "Hold" must not turn the imported CUSTOMER_HOLD "Hold" row into rolled_back."""
    hold_agent = fake.add_flow("Hold", "AGENT_HOLD")
    fake.add_flow("Hold", "CUSTOMER_HOLD")
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    _put(aws, _key("Hold"), _payload("Hold", "CUSTOMER_HOLD"))
    _put(aws, _key("Bad"), _payload("Bad"))
    core["rollback_changes"].result = [
        {"resource_type": "contact_flow", "resource_name": "Hold", "id": hold_agent["Id"], "status": "restored"}
    ]
    body = lambda_handler.handler({"keys": [_key("Hold"), _key("Bad")]})["body"]
    assert _statuses(body) == {"Hold": "updated", "Bad": "failed"} and body["rolled_back"] == 0


def test_rollback_can_be_switched_off_per_request(aws, fake, core, monkeypatch):
    _rollback_fixture(aws, fake)
    body = lambda_handler.handler({"flow_names": ["Existing", "Bad"], "rollback_on_failure": False})["body"]
    assert core["begin_run"].calls == [((None,), {"journal": False})] and core["rollback_changes"].calls == []
    assert body["rollback"] is False and _statuses(body) == {"Existing": "updated", "Bad": "failed"}
    monkeypatch.setenv("ROLLBACK_ON_FAILURE", "false")
    lambda_handler.handler({"flow_names": ["Existing", "Bad"]})
    assert core["begin_run"].calls[-1] == ((None,), {"journal": False})


def test_batch_and_s3_imports_never_roll_back(aws, fake, core):
    _rollback_fixture(aws, fake)
    lambda_handler.handler({"action": "batch_import", "max_passes": 1, "rollback_on_failure": True})
    lambda_handler.handler(_s3_event(_key("Bad")))
    assert core["rollback_changes"].calls == []
    assert all(kwargs == {"journal": False} for _, kwargs in core["begin_run"].calls)


class _Context:
    def __init__(self, seconds):
        self.deadline = time.monotonic() + seconds
        self.aws_request_id = "req-1"

    def get_remaining_time_in_millis(self):
        return int((self.deadline - time.monotonic()) * 1000)


def test_time_reserve_grows_with_the_journal_and_triggers_rollback(aws, fake, core):
    for name in ("A", "B"):
        _put(aws, _key(name), _payload(name))
    core["journal_size"].result = 10  # reserve = 30 + 2 * (10 + 1) = 52 s > 45 s left
    response = lambda_handler.handler({"flow_names": ["A", "B"]}, _Context(45))
    body = response["body"]
    assert body["time_budget_exhausted"] is True and body["stopped_early"] is True
    assert sorted(p["resource_name"] for p in body["pending"]) == ["A", "B"]
    assert {p["key"] for p in body["pending"]} == {_key("A"), _key("B")}
    assert all(r["pending"] is True and r["error"] == "time budget exhausted" for r in body["results"])
    assert body["rollback"] is True and len(core["rollback_changes"].calls) == 1 and response["statusCode"] == 207
    # Without the journal the plain 30 s margin applies: 45 s is enough to import.
    body = lambda_handler.handler({"flow_names": ["A", "B"], "rollback_on_failure": False}, _Context(45))["body"]
    assert body["time_budget_exhausted"] is False and body["imported"] == 2


# --------------------------------------------------------------------------- release
def test_release_alias_after_a_clean_apply(aws, fake, core, sns, monkeypatch):
    monkeypatch.setenv("RELEASE_ALIAS_NAME", "live")
    _put(aws, _key("A"), _payload("A"))
    released = [
        {"resource_type": "contact_flow", "resource_name": "A", "version": 3, "alias_id": "al", "status": "released"}
    ]
    core["publish_release"].result = released
    response = lambda_handler.handler({"flow_names": ["A"]})
    assert response["statusCode"] == 200 and response["body"]["release"] == released
    (alias, results), _ = core["publish_release"].calls[0]
    assert alias == "live" and [r["resource_name"] for r in results] == ["A"]
    assert "[RELEASED] contact_flow A -> version 3" in sns[0]["Message"]
    core["publish_release"].result = [dict(released[0], status="release_failed", error="quota")]
    response = lambda_handler.handler({"flow_names": ["A"]})
    assert response["statusCode"] == 207 and "PARTIAL" in sns[-1]["Subject"]


def test_release_skipped_when_anything_did_not_import(aws, fake, core, monkeypatch):
    monkeypatch.setenv("RELEASE_ALIAS_NAME", "live")
    _put(aws, _key("A"), _payload("A"))
    body = lambda_handler.handler({"flow_names": ["A", "Missing"]})["body"]
    assert body["skipped"] == 1 and body["release"] is None and core["publish_release"].calls == []


# --------------------------------------------------------------------------- metrics and SNS
def test_metrics_after_every_apply(aws, fake, core, capsys, monkeypatch):
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "imp-test01-flow-importer")
    fake.add_flow("Bad", "CONTACT_FLOW")
    fake.fail_update_for.add("Bad")
    _put(aws, _key("Bad"), _payload("Bad"))
    _put(aws, _key("Ghost"), _payload("Ghost", target="Nowhere"))
    _put(aws, _key("Good"), _payload("Good"))
    lambda_handler.handler({"action": "batch_import", "max_passes": 1})
    (record,) = _metrics(capsys)
    assert record["Function"] == "imp-test01-flow-importer"
    assert {m["Name"] for m in record["_aws"]["CloudWatchMetrics"][0]["Metrics"]} == {
        "ResourcesImported",
        "ResourcesUnchanged",
        "ResourcesFailed",
        "ResourcesRolledBack",
        "LeftoverStubs",
        "UnresolvedReferences",
    }
    assert (record["ResourcesImported"], record["ResourcesFailed"], record["LeftoverStubs"]) == (1, 2, 1)
    assert record["UnresolvedReferences"] >= 1


def test_sns_summary_shows_mode_and_unchanged(aws, fake, core, sns, monkeypatch):
    _put(aws, _key("A"), _payload("A"))
    monkeypatch.setattr(
        flow_importer, "_import_document", lambda d, p=1, m=1: flow_importer._result(d, "unchanged", pass_num=p)
    )
    lambda_handler.handler({"action": "batch_import"})
    message = sns[0]["Message"]
    assert "Mode:        apply" in message and "Unchanged:   1" in message and "Unchanged (1)" in message
    assert sns[0]["Subject"].startswith("[Connect Import OK]") and "1 unchanged" in sns[0]["Subject"]


# --------------------------------------------------------------------------- S3 events
def test_s3_events_for_other_buckets_and_plan_deliveries_are_ignored(aws, fake, core):
    other = {"Records": [{"s3": {"bucket": {"name": "attacker-bucket"}, "object": {"key": _key("A")}}}]}
    response = lambda_handler.handler(other)
    assert response["statusCode"] == 200 and response["body"]["message"] == "no importable object in event"
    _put(aws, PLAN_KEY, _payload("A"))
    response = lambda_handler.handler(_s3_event(PLAN_KEY))
    assert response["body"]["message"] == "no importable object in event" and _writes(fake) == []


def test_s3_event_for_an_older_save_is_skipped(aws, fake, core):
    """Events are not ordered: the 09:00 event arriving after the 10:00 import must not roll the flow back."""
    _put(aws, _key("A", "20261029T090000Z"), _payload("A"))
    _put(aws, _key("A", "20261029T100000Z"), _payload("A"))
    response = lambda_handler.handler(_s3_event(_key("A", "20261029T090000Z")))
    body = response["body"]
    assert _statuses(body) == {_key("A", "20261029T090000Z"): "skipped"} and _writes(fake) == []
    assert body["results"][0]["reason"] == f"superseded by newer export {_key('A', '20261029T100000Z')}"


def test_s3_event_with_several_records_merges_bodies(aws, fake, core):
    _put(aws, _key("A"), _payload("A"))
    _put(aws, _key("B"), _payload("B"))
    event = {"Records": _s3_event(_key("A"))["Records"] + _s3_event(_key("B"))["Records"]}
    response = lambda_handler.handler(event)
    body = response["body"]
    assert response["statusCode"] == 200 and body["imported"] == 2 and body["trigger"] == "s3"
    assert body["rollback"] is False and body["release"] is None and body["passes"] == 1


# --------------------------------------------------------------------------- listing
def test_listing_truncation_is_reported(aws, fake, core, monkeypatch):
    for hour in ("09", "10", "11"):
        _put(aws, _key("A", f"20261029T{hour}0000Z"), _payload("A"))
    monkeypatch.setenv("LIST_MAX_OBJECTS", "2")  # archiving is off, so every run sees all three saves
    batch = lambda_handler.handler({"action": "batch_import"})["body"]
    assert batch["listing_truncated"] is True
    api = lambda_handler.handler({"flow_names": ["A"]})["body"]
    assert api["listing_truncated"] is True
    monkeypatch.delenv("LIST_MAX_OBJECTS")
    assert lambda_handler.handler({"flow_names": ["A"]})["body"]["listing_truncated"] is False
