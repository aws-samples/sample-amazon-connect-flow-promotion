# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Offline tests for promote.py (selection, dependencies, dry run). Run: pytest infra/scripts"""

import base64
import json
import os
import sys

import pytest

HERE = os.path.dirname(__file__)
sys.path.insert(0, HERE)
import promote  # noqa: E402


def token(kind, name):
    enc = base64.b64encode(name.encode()).decode().replace("=", "_eq_").replace("+", "_plus_").replace("/", "_slash_")
    return "${" + kind + "_" + enc + "}"


def write(root, folder, name, rtype, content=None):
    os.makedirs(os.path.join(root, folder), exist_ok=True)
    doc = {"resource_name": name, "resource_type": rtype, "type": "X", "description": "", "content": content or {}}
    with open(os.path.join(root, folder, name.replace(" ", "_") + ".json"), "w") as handle:
        json.dump(doc, handle)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    write(tmp_path, "contact-flow-modules", "Greeting", "contact_flow_module")
    write(tmp_path, "views", "Agent View", "view")
    write(tmp_path, "contact-flows", "Main IVR", "contact_flow", {"a": token("contact_flow_module", "Greeting"), "b": token("view", "Agent View"), "c": token("view", "Gone")})
    write(tmp_path, "contact-flows", "Other", "contact_flow")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_decode_round_trips_the_exporter_encoding():
    for name in ("Greeting", "A/B c+d=", "Sample (x) é"):
        assert promote.decode(token("view", name)[7:-1]) == name


def test_selection_is_exactly_what_was_asked_and_dependencies_are_reported(repo):
    chosen, notes = promote.select(promote.load_repo(), ["Main IVR"], include_deps=False)
    assert chosen == [("contact_flow", "Main IVR")]
    text = "\n".join(notes)
    assert "did not select" in text and "Greeting" in text and "Agent View" in text
    assert "'Gone'" in text and "not in the repository" in text


def test_include_dependencies_adds_modules_and_views_before_flows(repo):
    chosen, notes = promote.select(promote.load_repo(), ["Main IVR"], include_deps=True)
    assert chosen == [("contact_flow_module", "Greeting"), ("view", "Agent View"), ("contact_flow", "Main IVR")]


def test_all_and_unknown_names(repo):
    chosen, _ = promote.select(promote.load_repo(), ["ALL"], include_deps=False)
    assert len(chosen) == 4
    with pytest.raises(SystemExit):
        promote.select(promote.load_repo(), ["Nope"], include_deps=False)


class Result:
    def __init__(self, returncode, stdout, stderr):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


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


def test_dry_run_delivers_nothing_and_lists_the_plan(repo, monkeypatch, capsys):
    r = run(monkeypatch, capsys, RESOURCES="Main IVR,Greeting", CHANGE_ID="CHG1")
    assert r.returncode == 0 and "Dry run" in r.stdout and "Greeting" in r.stdout and "CHG1" in r.stdout


def test_empty_selection_fails_on_purpose(repo, monkeypatch, capsys):
    r = run(monkeypatch, capsys, RESOURCES="")
    assert r.returncode != 0 and "RESOURCES is empty" in (r.stderr + r.stdout)


def test_missing_delivery_settings_fail_before_any_aws_call(repo, monkeypatch, capsys):
    r = run(monkeypatch, capsys, RESOURCES="Main IVR", DRY_RUN="false", TARGET_REGION="", PROMOTION_ROLE_ARN="",
            IMPORT_BUCKET="bucket", IMPORTER_FUNCTION="")
    out = r.stderr + r.stdout
    assert r.returncode != 0
    assert "missing environment variable(s): TARGET_REGION, PROMOTION_ROLE_ARN, IMPORTER_FUNCTION" in out
    assert "delivered" not in out
