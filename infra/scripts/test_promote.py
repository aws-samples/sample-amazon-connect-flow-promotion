# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests for promote.py: selection, release manifests, plan, apply, order gate, approvals,
retries and continuation. Every AWS client is a fake. Run: pytest infra/scripts"""

import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
SHARED = os.path.join(HERE, "..", "..", "lambdas", "shared")
sys.path.insert(0, HERE)
import promote  # noqa: E402
import connect_template  # noqa: E402  (importable once promote has added the shared directory)

EXECUTION = "0f0e0d0c-1111-2222-3333-444455556666"
STARTER = "arn:aws:sts::123456789012:assumed-role/Operators/alice"
APPROVER = "arn:aws:sts::123456789012:assumed-role/Approvers/bob"


def token(kind, name):
    return connect_template.make_placeholder(kind, name)


def write(root, folder, name, rtype, content=None, **extra):
    os.makedirs(os.path.join(root, folder), exist_ok=True)
    doc = {"schema_version": 2, "resource_name": name, "resource_type": rtype, "type": "X", "status": "PUBLISHED",
           "description": "", "content": content or {}, **extra}
    with open(os.path.join(root, folder, connect_template.git_file_name(name)), "w") as handle:
        json.dump(doc, handle)
    return doc


def write_release(root, name, manifest):
    os.makedirs(os.path.join(root, "releases"), exist_ok=True)
    with open(os.path.join(root, "releases", f"{name}.json"), "w") as handle:
        json.dump(manifest, handle)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for name in ("RESOURCES", "RELEASE", "CHANGE_ID", "DRY_RUN", "INCLUDE_DEPENDENCIES", "ATOMIC", "PROMOTE_MODE",
                 "PROMOTE_AFTER", "ALLOW_UNPUBLISHED", "REQUIRE_APPROVAL", "REQUIRE_DISTINCT_APPROVER",
                 "PIPELINE_EXECUTION_ID", "PIPELINE_NAME", "PROMOTIONS_TABLE", "COMMIT_ID", "PLAN_VARIABLES_DIR"):
        monkeypatch.delenv(name, raising=False)
    write(tmp_path, "contact-flow-modules", "Greeting", "contact_flow_module")
    write(tmp_path, "views", "Agent View", "view")
    write(tmp_path, "contact-flows", "Main IVR", "contact_flow",
          {"a": token("contact_flow_module", "Greeting"), "b": token("view", "Agent View"), "c": token("view", "Gone"),
           "q": token("queue", "Sales")},
          references={token("queue", "Sales"): {"type": "queue", "name": "Sales"}})
    write(tmp_path, "contact-flows", "Other", "contact_flow")
    monkeypatch.chdir(tmp_path)
    return tmp_path


# --------------------------------------------------------------------------- fake AWS
class FakeSts:
    def __init__(self, aws):
        self.aws = aws

    def assume_role(self, **kwargs):
        self.aws.assumed.append(kwargs)
        return {"Credentials": {"AccessKeyId": "AKIA", "SecretAccessKey": "secret", "SessionToken": "token",
                                "Expiration": datetime.now(timezone.utc) + self.aws.session_length}}

    def get_caller_identity(self):
        return {"Arn": "arn:aws:sts::123456789012:assumed-role/Operators/carol@example.com"}


class FakeS3:
    def __init__(self, aws):
        self.aws = aws

    def put_object(self, **kwargs):
        self.aws.delivered.append(kwargs["Key"])


class FakeLambda:
    def __init__(self, aws):
        self.aws = aws

    def invoke(self, FunctionName, Payload):
        self.aws.invocations.append(json.loads(Payload))
        response = self.aws.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        result = {"FunctionError": "Unhandled"} if "errorType" in response else {}
        return {"Payload": io.BytesIO(json.dumps(response).encode()), **result}


class FakeDynamo:
    def __init__(self, aws):
        self.aws = aws

    def get_item(self, TableName, Key, ConsistentRead):
        item = self.aws.table.get((Key["environment"]["S"], Key["resource"]["S"]))
        return {"Item": item} if item else {}

    def put_item(self, TableName, Item):
        if self.aws.put_error:
            raise self.aws.put_error
        self.aws.table[(Item["environment"]["S"], Item["resource"]["S"])] = Item


class FakeCodePipeline:
    def __init__(self, aws):
        self.aws = aws

    def get_pipeline_execution(self, pipelineName, pipelineExecutionId):
        return {"pipelineExecution": self.aws.execution}

    def list_action_executions(self, **kwargs):
        pages = self.aws.action_pages
        index = int(kwargs.get("nextToken", 0))
        page = {"actionExecutionDetails": pages[index]}
        if index + 1 < len(pages):
            page["nextToken"] = str(index + 1)
        return page


class FakeAws:
    """Records every call promote.py makes; responses are queued per test."""

    def __init__(self):
        self.assumed, self.delivered, self.invocations, self.responses = [], [], [], []
        self.clients, self.table, self.put_error = [], {}, None
        self.session_length = timedelta(hours=1)
        self.execution = {"status": "InProgress", "trigger": {"triggerType": "StartPipelineExecution",
                                                              "triggerDetail": STARTER}}
        self.action_pages = [[approval(APPROVER)]]

    def client(self, service, **kwargs):
        self.clients.append((service, kwargs))
        return {"sts": FakeSts, "s3": FakeS3, "lambda": FakeLambda, "dynamodb": FakeDynamo,
                "codepipeline": FakeCodePipeline}[service](self)


def approval(by, minutes=0, status="Succeeded"):
    return {"stageName": "Approve", "actionName": "Approve", "status": status, "updatedBy": by,
            "lastUpdateTime": datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes)}


def importer(status=200, results=(), **body):
    return {"statusCode": status, "body": {"results": list(results), **body}}


def row(name, rtype="contact_flow", status="updated", **extra):
    return {"resource_name": name, "resource_type": rtype, "status": status, **extra}


def throttled():
    return ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "Rate exceeded"}}, "Invoke")


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(promote, "aws_client", fake.client)
    monkeypatch.setattr(promote, "sleep", lambda seconds: fake.clients.append(("sleep", seconds)))
    return fake


class Result:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    @property
    def output(self):
        return self.stdout + self.stderr


DELIVERY = {"TARGET_REGION": "us-east-1", "PROMOTION_ROLE_ARN": "arn:aws:iam::123456789013:role/connect-flows-test01-promotion",
            "IMPORT_BUCKET": "imports", "IMPORTER_FUNCTION": "connect-flows-test01-flow-importer",
            "SOURCE_ENV": "dev01", "PROMOTIONS_TABLE": "connect-flows-promotions",
            "PIPELINE_NAME": "connect-flows-promote-test01",
            "PIPELINE_EXECUTION_ID": EXECUTION, "COMMIT_ID": "abc123"}


def run(monkeypatch, capsys, **env):
    """Run promote.main() in-process (as the CodeBuild step would) and capture its exit and output."""
    for name, value in {"DRY_RUN": "true", "TARGET_ENV": "test01", "TARGET_REGION": "us-east-1", **env}.items():
        monkeypatch.setenv(name, value)
    code, message = 0, ""
    try:
        promote.main()
    except SystemExit as exc:
        code, message = (1, str(exc.code)) if isinstance(exc.code, str) else (exc.code or 0, "")
    out = capsys.readouterr()
    return Result(code, out.out, out.err + message)


def apply(monkeypatch, capsys, **env):
    return run(monkeypatch, capsys, **{**DELIVERY, "DRY_RUN": "false", "PROMOTE_MODE": "apply", **env})


def plan(monkeypatch, capsys, **env):
    return run(monkeypatch, capsys, **{**DELIVERY, "DRY_RUN": "false", "PROMOTE_MODE": "plan", **env})


# --------------------------------------------------------------------------- shared contract
def test_decode_round_trips_the_exporter_encoding():
    for name in ("Greeting", "A/B c+d=", "Sample (x) é"):
        assert promote.decode(token("view", name)[7:-1]) == name


def test_the_template_contract_comes_from_connect_template_only():
    assert promote.TYPE_FOLDER is connect_template.FOLDERS
    assert not hasattr(promote, "PLACEHOLDER")
    source = open(os.path.join(HERE, "promote.py"), encoding="utf-8").read()
    assert "b64decode" not in source and "_eq_" not in source and "hashlib" not in source


def test_runs_standalone_next_to_connect_template_as_the_buildspec_writes_them(repo, tmp_path_factory):
    build_dir = tmp_path_factory.mktemp("promote")
    shutil.copy(os.path.join(HERE, "promote.py"), build_dir)
    shutil.copy(os.path.join(SHARED, "connect_template.py"), build_dir)
    env = {"PATH": os.environ.get("PATH", ""), "RESOURCES": "Main IVR", "DRY_RUN": "true", "TARGET_ENV": "test01",
           "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, str(build_dir / "promote.py")], cwd=repo, env=env,
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert "contact_flow" in done.stdout and "Dry run" in done.stdout


# --------------------------------------------------------------------------- selection
def test_selection_is_exactly_what_was_asked_and_dependencies_are_reported(repo):
    chosen, notes = promote.select(promote.load_repo(), ["Main IVR"], include_deps=False)
    assert chosen == [("contact_flow", "Main IVR")]
    text = "\n".join(notes)
    assert "did not select" in text and "Greeting" in text and "Agent View" in text
    assert "'Gone'" in text and "not in the repository" in text
    assert "Sales" not in text  # queues are not promotable: never reported as dependencies


def test_include_dependencies_adds_modules_and_views_before_flows(repo):
    chosen, notes = promote.select(promote.load_repo(), ["Main IVR"], include_deps=True)
    assert chosen == [("contact_flow_module", "Greeting"), ("view", "Agent View"), ("contact_flow", "Main IVR")]


def test_all_and_unknown_names(repo):
    chosen, _ = promote.select(promote.load_repo(), ["ALL"], include_deps=False)
    assert len(chosen) == 4
    with pytest.raises(SystemExit):
        promote.select(promote.load_repo(), ["Nope"], include_deps=False)


def test_unknown_name_suggests_the_close_match(repo):
    with pytest.raises(SystemExit) as exc:
        promote.select(promote.load_repo(), ["main ivr"], include_deps=False)
    assert "Did you mean: 'main ivr' -> 'Main IVR'" in str(exc.value.code)


def test_dry_run_delivers_nothing_and_lists_the_plan(repo, monkeypatch, capsys, aws):
    r = run(monkeypatch, capsys, RESOURCES="Main IVR,Greeting", CHANGE_ID="CHG1")
    assert r.returncode == 0 and "Dry run" in r.stdout and "Greeting" in r.stdout and "CHG1" in r.stdout
    assert aws.clients == []  # local only: no AWS call at all


def test_empty_selection_fails_on_purpose(repo, monkeypatch, capsys):
    r = run(monkeypatch, capsys, RESOURCES="")
    assert r.returncode != 0 and "RESOURCES is empty" in r.output


@pytest.mark.parametrize("env, message", [
    ({"RESOURCES": "none", "RELEASE": "none"}, "RESOURCES is empty and RELEASE is none"),
    ({"RESOURCES": " , "}, "RESOURCES is empty"),
    ({"RESOURCES": "Main IVR", "RELEASE": "r1"}, "give exactly one"),
    ({"RESOURCES": "ALL,Main IVR"}, "ALL cannot be combined"),
    ({"RESOURCES": "Main IVR", "DRY_RUN": "yes"}, "DRY_RUN must be true or false"),
    ({"RESOURCES": "Main IVR", "PROMOTE_MODE": "deploy"}, "PROMOTE_MODE must be plan or apply"),
])
def test_selection_errors(repo, monkeypatch, capsys, env, message):
    r = run(monkeypatch, capsys, **env)
    assert r.returncode != 0 and message in r.output


def test_duplicate_and_foreign_templates_are_rejected(repo, monkeypatch, capsys):
    with open(repo / "contact-flows" / "Copy.json", "w") as handle:
        json.dump({"resource_name": "Other", "resource_type": "contact_flow", "content": {}}, handle)
    r = run(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "both hold contact_flow 'Other'" in r.output
    os.remove(repo / "contact-flows" / "Copy.json")
    with open(repo / "views" / "Stray.json", "w") as handle:
        json.dump({"resource_name": "Stray", "resource_type": "contact_flow"}, handle)
    r = run(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "is not a view template" in r.output


def test_newer_schema_version_is_refused(repo, monkeypatch, capsys):
    write(repo, "contact-flows", "Future", "contact_flow", schema_version=3)
    r = run(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "schema_version 3 is not supported" in r.output


def test_missing_delivery_settings_fail_before_any_aws_call(repo, monkeypatch, capsys, aws):
    r = run(monkeypatch, capsys, RESOURCES="Main IVR", DRY_RUN="false", TARGET_REGION="", PROMOTION_ROLE_ARN="",
            IMPORT_BUCKET="bucket", IMPORTER_FUNCTION="")
    assert r.returncode != 0
    assert "missing environment variable(s): TARGET_REGION, PROMOTION_ROLE_ARN, IMPORTER_FUNCTION" in r.output
    assert "delivered" not in r.output and aws.clients == []


# --------------------------------------------------------------------------- release manifests
def test_release_manifest_selects_and_supplies_change_and_dependencies(repo, monkeypatch, capsys):
    write_release(repo, "2025.01-r1", {"resources": ["Main IVR"], "change_id": "CHG77", "include_dependencies": True,
                                       "description": "January"})
    r = run(monkeypatch, capsys, RELEASE="2025.01-r1", RESOURCES="none")
    assert r.returncode == 0, r.output
    assert "release 2025.01-r1" in r.stdout and "CHG77" in r.stdout
    assert "Greeting" in r.stdout and "Agent View" in r.stdout  # include_dependencies from the manifest


def test_release_manifest_change_id_yields_to_an_explicit_change_id(repo, monkeypatch, capsys):
    write_release(repo, "r1", {"resources": ["Other"], "change_id": "CHG77"})
    r = run(monkeypatch, capsys, RELEASE="r1", CHANGE_ID="CHG99")
    assert r.returncode == 0 and "CHG99" in r.stdout and "CHG77" not in r.stdout


def test_release_manifest_include_dependencies_wins_over_the_variable(repo, monkeypatch, capsys):
    write_release(repo, "r1", {"resources": ["Main IVR"], "include_dependencies": False})
    r = run(monkeypatch, capsys, RELEASE="r1", INCLUDE_DEPENDENCIES="true")
    assert r.returncode == 0 and "INCLUDE_DEPENDENCIES is ignored" in r.stdout
    assert "\n  contact_flow_module" not in r.stdout and "\n  contact_flow " in r.stdout


@pytest.mark.parametrize("name, manifest, message", [
    ("../etc", None, "not a valid release name"),
    ("a" * 101, None, "not a valid release name"),
    ("missing", None, "is not in this commit"),
    ("bad", "not json", "is not valid JSON"),
    ("bad", [], "must be a JSON object"),
    ("bad", {"resources": []}, "'resources' must be a non-empty list"),
    ("bad", {"resources": ["Other", 3]}, "'resources' must be a non-empty list"),
    ("bad", {"resources": ["Other"], "include_dependencies": "yes"}, "'include_dependencies' must be true or false"),
    ("bad", {"resources": ["Other"], "change_id": 5}, "'change_id' must be a string"),
    ("bad", {"resources": ["Other"], "approvers": ["me"]}, "unknown field(s) ['approvers']"),
    ("bad", {"resources": ["Nope"]}, "not found in the repository: ['Nope']"),
])
def test_release_manifest_errors(repo, monkeypatch, capsys, name, manifest, message):
    if manifest is not None:
        os.makedirs(repo / "releases", exist_ok=True)
        with open(repo / "releases" / f"{name}.json", "w") as handle:
            handle.write(manifest if isinstance(manifest, str) else json.dumps(manifest))
    r = run(monkeypatch, capsys, RELEASE=name)
    assert r.returncode != 0 and message in r.output


# --------------------------------------------------------------------------- unpublished templates
def test_unpublished_template_is_refused(repo, monkeypatch, capsys, aws):
    write(repo, "contact-flows", "Draft", "contact_flow", status="SAVED")
    r = apply(monkeypatch, capsys, RESOURCES="Draft")
    assert r.returncode != 0 and "unpublished template(s) (status SAVED)" in r.output
    assert aws.delivered == [] and aws.invocations == []


def test_unpublished_template_is_allowed_where_the_environment_allows_it(repo, monkeypatch, capsys, aws):
    write(repo, "contact-flows", "Draft", "contact_flow", status="SAVED")
    aws.responses = [importer(results=[row("Draft", status="created")])]
    r = apply(monkeypatch, capsys, RESOURCES="Draft", ALLOW_UNPUBLISHED="true")
    assert r.returncode == 0, r.output
    assert "unpublished (status SAVED); allowed" in r.stdout


# --------------------------------------------------------------------------- plan
def test_plan_delivers_under_plans_and_runs_the_importer_read_only(repo, monkeypatch, capsys, aws, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("plan-variables")
    aws.responses = [importer(results=[
        row("Main IVR", status="planned", action="update",
            changes={"actions_added": 2, "actions_removed": 0, "actions_changed": 1}),
    ], plan={"create": 0, "update": 1, "unchanged": 0, "unresolved": 0}, mode="plan")]
    r = plan(monkeypatch, capsys, RESOURCES="Main IVR", CHANGE_ID="CHG1", PLAN_VARIABLES_DIR=str(out_dir))
    assert r.returncode == 0, r.output
    key = f"plans/{EXECUTION}/connect-exports/contact-flows/dev01/Main_IVR.json"
    assert aws.delivered == [key]
    assert aws.invocations == [{"source_env": "dev01", "bucket": "imports", "keys": [key], "change_id": "CHG1", "mode": "plan"}]
    assert "update" in r.stdout and "(blocks +2 -0 ~1)" in r.stdout
    assert "references: queue Sales" in r.stdout  # decoded from the template's references block
    summary = (out_dir / "PLAN_SUMMARY").read_text()
    assert summary.startswith("selection (CHG1) -> test01: 0 create, 1 update, 0 unchanged, 0 unresolved")
    assert "update: Main IVR" in summary and len(summary) <= 300
    assert aws.table == {}  # a plan records nothing


def test_plan_fails_on_unresolved_references_and_prints_them(repo, monkeypatch, capsys, aws, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("plan-variables")
    aws.responses = [importer(207, results=[row("Main IVR", status="failed", action="create", unresolved=[
        {"token": "queue", "key": "Sales", "reason": "not found in target"}])],
        plan={"create": 0, "update": 0, "unchanged": 0, "unresolved": 1})]
    r = plan(monkeypatch, capsys, RESOURCES="Main IVR", PLAN_VARIABLES_DIR=str(out_dir))
    assert r.returncode != 0 and "the plan is not clean" in r.output
    assert "unresolved queue 'Sales': not found in target" in r.stdout
    assert "1 unresolved" in (out_dir / "PLAN_SUMMARY").read_text()


def test_plan_fails_when_a_selected_resource_is_missing_from_the_plan(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Other", status="planned", action="unchanged")])]
    r = plan(monkeypatch, capsys, RESOURCES="Main IVR,Other")
    assert r.returncode != 0 and "contact_flow 'Main IVR': not in the plan" in r.output


def test_plan_summary_is_capped_at_300_characters(repo, monkeypatch, capsys):
    monkeypatch.setenv("TARGET_ENV", "prod")
    rows = [row(f"Flow number {i} with a long name", status="planned", action="create") for i in range(40)]
    summary = promote.plan_summary("release r1", "CHG1", promote.plan_counts({}, rows), rows)
    assert len(summary) == 300 and summary.endswith("...") and summary.startswith("release r1 (CHG1) -> prod: 40 create")


def test_plan_without_a_pipeline_uses_a_random_plan_id(repo, monkeypatch, capsys, aws):
    monkeypatch.delenv("PIPELINE_EXECUTION_ID", raising=False)
    aws.responses = [importer(results=[row("Other", status="planned", action="create")])]
    r = plan(monkeypatch, capsys, RESOURCES="Other", PIPELINE_EXECUTION_ID="")
    assert r.returncode == 0, r.output
    assert aws.delivered[0].startswith("plans/") and EXECUTION not in aws.delivered[0]
    assert aws.assumed[0]["SourceIdentity"] == "manual-carol@example.com"


def test_dry_run_plan_contacts_nothing_but_still_feeds_the_approval(repo, monkeypatch, capsys, aws, tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("plan-variables")
    r = run(monkeypatch, capsys, RESOURCES="Other", PROMOTE_MODE="plan", PLAN_VARIABLES_DIR=str(out_dir))
    assert r.returncode == 0 and aws.clients == []
    assert "dry run" in (out_dir / "PLAN_SUMMARY").read_text()


# --------------------------------------------------------------------------- apply
def test_apply_invokes_with_keys_atomic_and_records_the_promotion(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Main IVR", status="updated"), row("Other", status="unchanged")])]
    r = apply(monkeypatch, capsys, RESOURCES="Main IVR,Other", CHANGE_ID="CHG1")
    assert r.returncode == 0, r.output
    keys = ["connect-exports/contact-flows/dev01/Main_IVR.json", "connect-exports/contact-flows/dev01/Other.json"]
    assert aws.delivered == keys
    assert aws.invocations == [{"source_env": "dev01", "bucket": "imports", "keys": keys, "change_id": "CHG1",
                                "mode": "apply", "rollback_on_failure": True}]
    item = aws.table[("test01", "contact_flow#Main IVR")]
    document = json.load(open(repo / "contact-flows" / "Main_IVR.json"))
    assert item["sha256"]["S"] == connect_template.document_sha256(document)
    assert item["commit_id"]["S"] == "abc123" and item["change_id"]["S"] == "CHG1"
    assert item["execution_id"]["S"] == EXECUTION and "approved_by" not in item
    assert ("test01", "contact_flow#Other") in aws.table  # unchanged counts as promoted
    assert "Promotion complete." in r.stdout


def test_atomic_false_turns_rollback_off(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", ATOMIC="false")
    assert r.returncode == 0 and aws.invocations[0]["rollback_on_failure"] is False


@pytest.mark.parametrize("status", ["failed", "skipped", "rolled_back"])
def test_apply_fails_and_records_nothing_on_any_failed_resource(repo, monkeypatch, capsys, aws, status):
    aws.responses = [importer(207, results=[row("Main IVR", status=status, error="boom"), row("Other", status="created")],
                              rollback=status == "rolled_back")]
    r = apply(monkeypatch, capsys, RESOURCES="Main IVR,Other")
    assert r.returncode != 0 and f"contact_flow 'Main IVR': {status}" in r.output
    assert aws.table == {}


def test_apply_fails_on_a_release_alias_failure(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(207, results=[row("Other")], release=[
        {"resource_type": "contact_flow", "resource_name": "Other", "status": "release_failed", "error": "quota"}])]
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "release alias for contact_flow 'Other': release_failed quota" in r.output


@pytest.mark.parametrize("response, message", [
    (importer(400, error="keys must start with connect-exports/"), "rejected the request (HTTP 400): keys must start"),
    ({"errorType": "Runtime.ImportModuleError", "errorMessage": "No module"}, "the importer failed: Runtime.ImportModuleError"),
])
def test_apply_fails_on_an_importer_error(repo, monkeypatch, capsys, aws, response, message):
    aws.responses = [response]
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and message in r.output and aws.table == {}


def test_recording_failure_fails_the_build_with_a_retry_hint(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Other")])]
    aws.put_error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "PutItem")
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "recording them in connect-flows-promotions failed" in r.output


# --------------------------------------------------------------------------- throttling and continuation
def test_throttled_importer_is_retried_with_backoff(repo, monkeypatch, capsys, aws):
    aws.responses = [throttled(), throttled(), importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode == 0, r.output
    assert len(aws.invocations) == 3
    assert [s for kind, s in aws.clients if kind == "sleep"] == [5, 10]
    assert all(kw["config"].retries["max_attempts"] == 0 for kind, kw in aws.clients if kind == "lambda")


def test_throttling_gives_up_after_about_ten_minutes(repo, monkeypatch, capsys, aws):
    aws.responses = [throttled() for _ in range(30)]
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode != 0 and "stayed busy (TooManyRequestsException) for 600 s" in r.output
    assert sum(s for kind, s in aws.clients if kind == "sleep") == 600 and aws.table == {}


def test_other_invoke_errors_are_not_retried(repo, monkeypatch, capsys, aws):
    aws.responses = [ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Invoke")]
    with pytest.raises(ClientError):
        apply(monkeypatch, capsys, RESOURCES="Other")
    assert len(aws.invocations) == 1


def test_non_atomic_run_continues_pending_keys(repo, monkeypatch, capsys, aws):
    other = "connect-exports/contact-flows/dev01/Other.json"
    aws.responses = [
        importer(207, results=[row("Main IVR", status="created")], time_budget_exhausted=True,
                 pending=[{"resource_type": "contact_flow", "resource_name": "Other", "key": other}]),
        importer(results=[row("Other", status="updated")]),
    ]
    r = apply(monkeypatch, capsys, RESOURCES="Main IVR,Other", ATOMIC="false")
    assert r.returncode == 0, r.output
    assert [i["keys"] for i in aws.invocations] == [["connect-exports/contact-flows/dev01/Main_IVR.json", other], [other]]
    assert {k[1] for k in aws.table} == {"contact_flow#Main IVR", "contact_flow#Other"}


def test_non_atomic_continuation_goes_on_after_a_failure_but_the_build_fails(repo, monkeypatch, capsys, aws):
    aws.responses = [
        importer(207, results=[row("Main IVR", status="failed", error="InvalidContactFlowException")],
                 pending=[{"resource_type": "contact_flow", "resource_name": "Other"}]),
        importer(results=[row("Other", status="updated")]),
    ]
    r = apply(monkeypatch, capsys, RESOURCES="Main IVR,Other", ATOMIC="false")
    assert len(aws.invocations) == 2 and r.returncode != 0
    assert "contact_flow 'Main IVR': failed" in r.output and aws.table == {}


def test_continuation_stops_after_five_rounds(repo, monkeypatch, capsys, aws):
    pending = [{"resource_type": "contact_flow", "resource_name": "Other"}]  # key looked up from the delivery
    aws.responses = [importer(207, pending=pending) for _ in range(6)]
    r = apply(monkeypatch, capsys, RESOURCES="Other", ATOMIC="false")
    assert r.returncode != 0 and "not processed (importer time budget)" in r.output
    assert len(aws.invocations) == 6 and aws.invocations[-1]["keys"] == ["connect-exports/contact-flows/dev01/Other.json"]
    assert aws.table == {}


def test_atomic_run_never_continues_pending_keys(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(207, results=[row("Main IVR", status="rolled_back")], rollback=True,
                              pending=[{"resource_type": "contact_flow", "resource_name": "Other"}])]
    r = apply(monkeypatch, capsys, RESOURCES="Main IVR,Other")
    assert r.returncode != 0 and len(aws.invocations) == 1
    assert "ATOMIC=false lets a promotion continue" in r.output


# --------------------------------------------------------------------------- order gate
def promoted(aws, env, name, document, rtype="contact_flow"):
    aws.table[(env, f"{rtype}#{name}")] = {"environment": {"S": env}, "resource": {"S": f"{rtype}#{name}"},
                                           "sha256": {"S": connect_template.document_sha256(document)},
                                           "commit_id": {"S": "abc123"}, "promoted_at": {"S": "2025-01-01T00:00:00+00:00"}}


def test_order_gate_passes_when_the_previous_environment_got_the_same_templates(repo, monkeypatch, capsys, aws):
    promoted(aws, "staging", "Other", json.load(open(repo / "contact-flows" / "Other.json")))
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", PROMOTE_AFTER="staging", TARGET_ENV="prod")
    assert r.returncode == 0, r.output
    assert "Order gate passed" in r.stdout and ("prod", "contact_flow#Other") in aws.table


@pytest.mark.parametrize("mode", ["plan", "apply"])
def test_order_gate_fails_before_delivery(repo, monkeypatch, capsys, aws, mode):
    promoted(aws, "staging", "Main IVR", {"something": "else"})
    r = run(monkeypatch, capsys, **{**DELIVERY, "DRY_RUN": "false", "PROMOTE_MODE": mode, "RESOURCES": "Main IVR,Other",
                                    "PROMOTE_AFTER": "staging", "TARGET_ENV": "prod"})
    assert r.returncode != 0 and "order gate: promote to staging first" in r.output
    assert "contact_flow 'Main IVR' differs from what staging got (commit abc123" in r.output
    assert "contact_flow 'Other' was never promoted to staging" in r.output
    assert aws.delivered == [] and aws.assumed == []


def test_order_gate_needs_the_promotions_table(repo, monkeypatch, capsys, aws):
    r = apply(monkeypatch, capsys, RESOURCES="Other", PROMOTE_AFTER="staging", PROMOTIONS_TABLE="")
    assert r.returncode != 0 and "PROMOTIONS_TABLE is not" in r.output


# --------------------------------------------------------------------------- approvals and audit
def test_assume_role_sets_a_source_identity_for_the_execution(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", CHANGE_ID="CHG 1/2")
    assert r.returncode == 0, r.output
    assert aws.assumed == [{"RoleArn": DELIVERY["PROMOTION_ROLE_ARN"], "RoleSessionName": "promote-CHG-1-2",
                            "SourceIdentity": f"pipeline-{EXECUTION}"}]


def test_credentials_are_refreshed_before_they_run_out(repo, monkeypatch, capsys, aws):
    aws.session_length = timedelta(minutes=20)  # less than the margin: every client gets fresh credentials
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other")
    assert r.returncode == 0 and len(aws.assumed) == 2  # S3 delivery, then the importer
    assert {a["SourceIdentity"] for a in aws.assumed} == {f"pipeline-{EXECUTION}"}


def test_approver_is_recorded(repo, monkeypatch, capsys, aws):
    aws.action_pages = [[approval(STARTER, 0, "Failed")], [approval(APPROVER, 5)]]
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", REQUIRE_APPROVAL="true")
    assert r.returncode == 0, r.output
    assert aws.table[("test01", "contact_flow#Other")]["approved_by"]["S"] == APPROVER


def test_unreadable_approver_only_warns_without_require_distinct_approver(repo, monkeypatch, capsys, aws):
    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListActionExecutions")

    monkeypatch.setattr(FakeCodePipeline, "list_action_executions", lambda self, **kwargs: denied(**kwargs))
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", REQUIRE_APPROVAL="true")
    assert r.returncode == 0 and "WARNING: could not read the approver" in r.stdout
    assert "approved_by" not in aws.table[("test01", "contact_flow#Other")]


def test_distinct_approver_passes_when_someone_else_approved(repo, monkeypatch, capsys, aws):
    aws.responses = [importer(results=[row("Other")])]
    r = apply(monkeypatch, capsys, RESOURCES="Other", REQUIRE_APPROVAL="true", REQUIRE_DISTINCT_APPROVER="true")
    assert r.returncode == 0, r.output
    assert f"Approved by {APPROVER} (started by {STARTER})" in r.stdout


@pytest.mark.parametrize("change, message", [
    ({"action_pages": [[approval(STARTER.upper())]]}, "started this execution and approved it"),
    ({"action_pages": [[]]}, "cannot verify the approval"),
    ({"execution": {"status": "Succeeded", "trigger": {"triggerDetail": STARTER}}}, "not InProgress"),
    ({"execution": {"status": "InProgress", "trigger": {}}}, "cannot verify the approval"),
])
def test_distinct_approver_failures_stop_before_delivery(repo, monkeypatch, capsys, aws, change, message):
    for name, value in change.items():
        setattr(aws, name, value)
    r = apply(monkeypatch, capsys, RESOURCES="Other", REQUIRE_APPROVAL="true", REQUIRE_DISTINCT_APPROVER="true")
    assert r.returncode != 0 and message in r.output
    assert aws.delivered == [] and aws.invocations == []


def test_distinct_approver_needs_the_pipeline_context(repo, monkeypatch, capsys, aws):
    r = apply(monkeypatch, capsys, RESOURCES="Other", REQUIRE_DISTINCT_APPROVER="true", PIPELINE_EXECUTION_ID="")
    assert r.returncode != 0 and "promote through the pipeline" in r.output and aws.delivered == []
