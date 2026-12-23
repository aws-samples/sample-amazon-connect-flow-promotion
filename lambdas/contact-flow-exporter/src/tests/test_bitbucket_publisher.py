# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_bitbucket_publisher.py — Tests for the dulwich Git publisher

Every Git test patches at the clone boundary: ``_get_or_clone_repo`` returns a
``tmp_path``-backed clone whose ``origin`` is a bare repo in ``tmp_path``, so
commit/push/delete run for real without any network or real Bitbucket - an
earlier suite cloned the fixture URL and failed with ``NotGitRepository``.
The error taxonomy is driven by patching ``dulwich.porcelain.push``.

Regressions locked down: the Git document must be the WRAPPED shape carrying
the SPECIFIC flow type (importing ``type: CONTACT_FLOW`` for an AGENT_HOLD flow
failed with ``InvalidContactFlowException``); a CAPTCHA lockout ("CAPTCHA
required") must never be retried - automated retries extended the lockout;
a corrupt /tmp clone ("object header exceeds maximum size") is re-cloned once;
``BITBUCKET_LOCAL_REPO_PATH`` cannot point ``rmtree`` outside the temp dir
(CWE-23); and the public API never raises.
"""

import io
import json
import os
import tempfile
import types
import zlib
from urllib.parse import urlsplit

import pytest
from dulwich import porcelain
from dulwich.repo import Repo

import bitbucket_publisher as bp
import connect_template
from conftest import IID
from connect_template import make_placeholder

FLOW_PAYLOAD = {
    "resource_name": "FL-IVR-AgentHold",
    "resource_type": "contact_flow",
    "contact_flow_type": "AGENT_HOLD",
    "description": "hold",
    "content": {"Version": "2019-10-30", "Actions": []},
    "arn_substitutions": {},
}
MODULE_PAYLOAD = {
    "resource_name": "MOD-Auth",
    "resource_type": "contact_flow_module",
    "contact_flow_type": "CONTACT_FLOW_MODULE",
    "description": "",
    "content": {"Actions": []},
    "module_settings": '{"InputParameters":[]}',
    "external_invocation_configuration": {"Enabled": True},
}


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """Bare 'Bitbucket' repo with an initial commit on ``main``."""
    bare = tmp_path / "scm" / "proj" / "repo.git"
    bare.parent.mkdir(parents=True)
    Repo.init_bare(str(bare), mkdir=True)
    seed = tmp_path / "seed"
    porcelain.init(str(seed))
    (seed / "README.md").write_text("seed\n")
    porcelain.add(str(seed), paths=[str(seed / "README.md")])
    porcelain.commit(str(seed), message=b"seed", author=b"t <t@t>", committer=b"t <t@t>")
    porcelain.push(
        str(seed),
        str(bare),
        refspecs=[b"HEAD:refs/heads/main"],
        outstream=open(os.devnull, "wb"),
        errstream=open(os.devnull, "wb"),
    )
    Repo(str(bare)).refs.set_symbolic_ref(b"HEAD", b"refs/heads/main")
    clone_dir = tmp_path / "clone"
    porcelain.clone(str(bare), str(clone_dir), branch=b"main", errstream=io.BytesIO(), outstream=io.BytesIO())
    repo = Repo(str(clone_dir))
    urls = []
    rebase = bp._rebase_local_on_remote  # captured: tests may patch the module attribute

    def get_or_clone(url):
        urls.append(url)
        rebase(repo)
        return repo

    monkeypatch.setattr(bp, "_get_or_clone_repo", get_or_clone)
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_BASE_URL", "https://bitbucket.example")
    monkeypatch.setenv("BITBUCKET_PROJECT", "proj")
    monkeypatch.setenv("BITBUCKET_REPO", "repo")
    monkeypatch.setenv("BITBUCKET_BRANCH", "main")
    monkeypatch.setenv("BITBUCKET_USERNAME", "svc")
    monkeypatch.setenv("BITBUCKET_PAT", "tok")
    return types.SimpleNamespace(bare=bare, repo=repo, urls=urls)


def _remote_files(remote, tmp_path, name="verify"):
    target = tmp_path / name
    porcelain.clone(str(remote.bare), str(target), branch=b"main", errstream=io.BytesIO(), outstream=io.BytesIO())
    return target


def _failing_push(monkeypatch, message, times=None, calls=None):
    """Make ``porcelain.push`` raise ``message`` (``times`` times, then push for real)."""
    real_push = porcelain.push
    calls = calls if calls is not None else []

    def push(*args, **kwargs):
        calls.append(1)
        if times is None or len(calls) <= times:
            raise message if isinstance(message, BaseException) else Exception(message)
        return real_push(*args, **kwargs)

    monkeypatch.setattr(porcelain, "push", push)
    return calls


# --------------------------------------------------------------- payload shape
def test_wrapped_format_carries_specific_flow_type():
    wrapped = bp._extract_flow_content("contact_flow", FLOW_PAYLOAD)
    assert list(wrapped) == [
        "schema_version",
        "resource_name",
        "resource_type",
        "type",
        "status",
        "description",
        "references",
        "content",
    ]
    assert wrapped["type"] == "AGENT_HOLD"


def test_wrapped_format_is_schema_v2_with_status_and_decoded_references():
    queue = make_placeholder("queue", "Sales")
    settings_ph = make_placeholder("lambda", "dev01-auth")
    payload = dict(FLOW_PAYLOAD, status="SAVED", content={"Actions": [{"Parameters": {"QueueId": queue}}]})
    wrapped = bp._extract_flow_content("contact_flow", payload)
    assert wrapped["schema_version"] == 2 and connect_template.schema_version_of(wrapped) == 2
    assert wrapped["status"] == "SAVED" and connect_template.is_unpublished(wrapped)
    assert wrapped["references"] == {queue: {"type": "queue", "name": "Sales"}}
    # A payload without a status is a published export (the readers' rule for templates without one).
    assert bp._extract_flow_content("view", {"resource_name": "v", "content": {}})["status"] == "PUBLISHED"
    # Module settings placeholders are part of a module's references.
    module = bp._extract_flow_content("contact_flow_module", dict(MODULE_PAYLOAD, module_settings=settings_ph))
    assert module["references"] == {settings_ph: {"type": "lambda", "name": "dev01-auth"}}
    # References the exporter computed travel unchanged.
    given = {"${x}": {"type": "queue", "name": "Q"}}
    assert bp._extract_flow_content("contact_flow", dict(FLOW_PAYLOAD, references=given))["references"] == given


def test_export_commit_message_carries_audit_trailers_and_drops_control_chars():
    payload = dict(
        FLOW_PAYLOAD,
        changed_by="arn:aws:sts::123456789012:assumed-role/Admin/jane\nInjected: yes",
        source_event_id="ev-1",
    )
    message = bp._export_commit_message("contact_flow", "F", payload, "dev01", IID)
    subject, _, trailers = message.partition("\n\n")
    assert subject == f"export(contact_flow): F [dev01/{IID}]"
    assert trailers.splitlines() == [
        "Changed-by: arn:aws:sts::123456789012:assumed-role/Admin/janeInjected: yes",
        "Event-id: ev-1",
    ]
    # No audit fields (bulk exports): subject only, no empty trailer block.
    assert bp._export_commit_message("view", "V", {}, "dev01", IID) == f"export(view): V [dev01/{IID}]"


def test_wrapped_format_module_extras_only_for_modules():
    wrapped = bp._extract_flow_content("contact_flow_module", MODULE_PAYLOAD)
    assert wrapped["type"] == "CONTACT_FLOW_MODULE"
    assert wrapped["module_settings"] == MODULE_PAYLOAD["module_settings"]
    assert wrapped["external_invocation_configuration"] == {"Enabled": True}
    flow = bp._extract_flow_content("contact_flow", dict(FLOW_PAYLOAD, module_settings="x"))
    assert "module_settings" not in flow and "external_invocation_configuration" not in flow
    assert bp._extract_flow_content("view", {"resource_name": "v"})["type"] == "VIEW"


# --------------------------------------------------------------- path sanitisation
def test_sanitize_rejects_traversal_outside_temp():
    default = bp._sanitize_local_repo_path(None)
    # The literal /tmp path is the attack input under test, not a temp file the test uses.
    assert bp._sanitize_local_repo_path("/tmp/../etc") == default  # nosec B108
    assert bp._sanitize_local_repo_path("/etc") == default
    assert bp._sanitize_local_repo_path(tempfile.gettempdir()) == default


def test_sanitize_accepts_path_under_temp():
    candidate = os.path.join(tempfile.gettempdir(), "my-clone")
    assert bp._sanitize_local_repo_path(candidate) == os.path.realpath(candidate)


# --------------------------------------------------------------- TLS
def test_ssl_verify_false_warns_and_custom_path_honoured(monkeypatch, tmp_path, caplog):
    import ssl

    monkeypatch.setenv("BITBUCKET_SSL_VERIFY", "false")
    assert bp._build_ssl_context().verify_mode == ssl.CERT_NONE
    assert "DISABLED" in caplog.text
    seen = []
    monkeypatch.setattr(ssl, "create_default_context", lambda cafile=None: seen.append(cafile) or object())
    pem = tmp_path / "ca.pem"
    pem.write_text("x")
    monkeypatch.setenv("BITBUCKET_SSL_VERIFY", str(pem))
    bp._build_ssl_context()
    monkeypatch.setenv("BITBUCKET_SSL_VERIFY", "true")
    monkeypatch.setattr(bp, "_BUNDLED_CA", str(tmp_path / "missing.pem"))
    bp._build_ssl_context()
    assert seen == [str(pem), None]
    assert "Bundled CA bundle not found" in caplog.text


# --------------------------------------------------------------- credentials
class _SecretsManager:
    def __init__(self, secret):
        self.secret, self.calls = secret, []

    def get_secret_value(self, SecretId):
        self.calls.append(SecretId)
        return {"SecretString": self.secret}


def test_credentials_are_lazy_and_cached(monkeypatch):
    import boto3

    sm = _SecretsManager(json.dumps({"username": "svc", "password": "pw"}))
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: sm)
    monkeypatch.setenv("BITBUCKET_AUTH_SECRET_NAME", "bb/secret")
    assert sm.calls == [] and bp._credentials_loaded is False
    assert bp._ensure_credentials() == ("svc", "pw")
    bp._ensure_credentials()
    assert sm.calls == ["bb/secret"]
    assert bp._credentials_loaded is True and bp._CREDENTIALS["header"].startswith("Basic ")
    for text in (repr(bp._CREDENTIALS), str(bp._CREDENTIALS), f"{bp._CREDENTIALS}"):
        assert "pw" not in text and bp._CREDENTIALS["header"] not in text and "***" in text and "svc" in text
    monkeypatch.delenv("BITBUCKET_AUTH_SECRET_NAME")
    monkeypatch.setenv("BITBUCKET_PAT", "envtok")
    assert bp._resolve_credentials() == (None, "envtok")  # env pair is the fallback
    monkeypatch.delenv("BITBUCKET_PAT")
    with pytest.raises(bp.BitbucketConfigError):
        bp._resolve_credentials()


def test_secrets_client_bypasses_proxy(monkeypatch):
    captured = {}
    import boto3

    sm = _SecretsManager("raw-token")
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: captured.update(kw) or sm)
    assert bp._load_credentials_from_secret("bb/secret") == (None, "raw-token")
    assert captured["config"].proxies == {}
    assert captured["config"].proxies_config == {"proxy_use_forwarding_for_https": False}


# --------------------------------------------------------------- end-to-end pushes
def test_push_writes_wrapped_file_to_remote(remote, tmp_path):
    result = bp.push_to_bitbucket("contact_flow", "FL-IVR-AgentHold", FLOW_PAYLOAD, IID, "dev01")
    assert result["success"] and result["changed"]
    (url,) = remote.urls  # credentials travel in the clone URL (fake values from the fixture)
    parsed = urlsplit(url)
    assert (parsed.username, parsed.password) == ("svc", "tok")
    assert (parsed.hostname, parsed.path) == ("bitbucket.example", "/scm/proj/repo.git")
    clone = _remote_files(remote, tmp_path)
    doc = json.loads((clone / "contact-flows" / "FL-IVR-AgentHold.json").read_text())
    assert doc["type"] == "AGENT_HOLD" and doc["resource_type"] == "contact_flow"


def test_single_export_commit_records_author_and_event_trailers(remote):
    payload = dict(FLOW_PAYLOAD, changed_by="arn:aws:sts::123456789012:assumed-role/Admin/jane", source_event_id="e-1")
    result = bp.push_to_bitbucket("contact_flow", "F", payload, IID, "dev01")
    message = remote.repo[result["commit"].encode("ascii")].message.decode("utf-8")
    assert message.splitlines()[-2:] == [
        "Changed-by: arn:aws:sts::123456789012:assumed-role/Admin/jane",
        "Event-id: e-1",
    ]


def test_push_unchanged_content_is_noop(remote):
    bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    second = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert second["success"] and second["changed"] is False


def test_manifest_merges_resource_types(remote, tmp_path):
    bp.push_manifest_to_bitbucket([{"resource_type": "contact_flow", "resource_name": "A"}], "dev01", IID, "T1")
    bp.push_manifest_to_bitbucket([{"resource_type": "view", "resource_name": "V"}], "dev01", IID, "T2")
    manifest = json.loads((_remote_files(remote, tmp_path) / "manifest.json").read_text())
    assert set(manifest["resources"]) == {"contact_flow", "view"}


def test_delete_stale_only_touches_one_folder(remote, tmp_path):
    for name in ("A", "B"):
        bp.push_to_bitbucket("contact_flow", name, dict(FLOW_PAYLOAD, resource_name=name), IID, "dev01")
    bp.push_to_bitbucket("view", "V", {"resource_name": "V", "content": {}}, IID, "dev01")
    result = bp.delete_stale_from_bitbucket("contact_flow", ["A"], "dev01", IID, "T")
    assert result["success"] and result["deleted"] == ["contact-flows/B.json"]
    clone = _remote_files(remote, tmp_path)
    assert (clone / "contact-flows" / "A.json").exists()
    assert not (clone / "contact-flows" / "B.json").exists()
    assert (clone / "views" / "V.json").exists()


def _commit_human_files(remote, tmp_path):
    """Commit files a human keeps in the export repository (release manifests, docs) to the remote."""
    work = _remote_files(remote, tmp_path, name="human")
    (work / "releases").mkdir()
    (work / "releases" / "R1.json").write_text('{"resources": ["A"]}\n')
    (work / "contact-flows").mkdir(exist_ok=True)
    (work / "contact-flows" / "notes.txt").write_text("hand-written\n")
    paths = [str(work / "releases" / "R1.json"), str(work / "contact-flows" / "notes.txt")]
    porcelain.add(str(work), paths=paths)
    porcelain.commit(str(work), message=b"human", author=b"h <h@h>", committer=b"h <h@h>")
    porcelain.push(str(work), str(remote.bare), refspecs=[b"refs/heads/main:refs/heads/main"],
                   outstream=io.BytesIO(), errstream=io.BytesIO())  # fmt: skip


def test_mirror_deletions_never_touch_releases_or_other_human_files(remote, tmp_path):
    bp.push_to_bitbucket("contact_flow", "A", dict(FLOW_PAYLOAD, resource_name="A"), IID, "dev01")
    bp.push_manifest_to_bitbucket([{"resource_type": "contact_flow", "resource_name": "A"}], "dev01", IID, "T")
    _commit_human_files(remote, tmp_path)
    for resource_type in ("contact_flow", "contact_flow_module", "view"):
        result = bp.delete_stale_from_bitbucket(resource_type, ["Other"], "dev01", IID, "T")
        assert all(bp._is_mirror_deletable(path) for path in result["deleted"]), result
    clone = _remote_files(remote, tmp_path)
    assert (clone / "releases" / "R1.json").exists() and (clone / "manifest.json").exists()
    assert (clone / "contact-flows" / "notes.txt").exists()
    assert not (clone / "contact-flows" / "A.json").exists()  # the exporter's own stale file is pruned


def test_mirror_deletions_refuse_a_folder_that_is_a_symlink(remote, tmp_path):
    _commit_human_files(remote, tmp_path)
    work = remote.repo.path
    bp._rebase_local_on_remote(remote.repo)
    os.symlink(os.path.join(work, "releases"), os.path.join(work, "views"))
    result = bp.delete_stale_from_bitbucket("view", ["Other"], "dev01", IID, "T")
    assert result["deleted"] == []
    assert (_remote_files(remote, tmp_path) / "releases" / "R1.json").exists()


@pytest.mark.parametrize(
    "path,allowed",
    [
        ("contact-flows/A.json", True),
        ("contact-flow-modules/M.json", True),
        ("views/V.json", True),
        ("releases/R1.json", False),
        ("manifest.json", False),
        ("contact-flows/manifest.json", False),
        ("contact-flows/sub/A.json", False),
        ("contact-flows/../releases/R1.json", False),
        ("contact-flows/.hidden.json", False),
        ("contact-flows/notes.txt", False),
        ("views/", False),
    ],
)
def test_only_exporter_owned_files_are_mirror_deletable(path, allowed):
    assert bp._is_mirror_deletable(path) is allowed


def test_delete_stale_refuses_empty_kept_list(remote):
    result = bp.delete_stale_from_bitbucket("contact_flow", [], "dev01", IID, "T")
    assert result == {"success": True, "skipped": True, "reason": "empty_kept_list", "deleted": []}


def test_delete_stale_gated_by_mirror_deletions(monkeypatch):
    monkeypatch.setenv("MIRROR_DELETIONS", "false")
    assert bp.delete_stale_from_bitbucket("view", ["x"], "dev01", IID, "T")["skipped"] is True


def test_push_skipped_when_disabled_or_unconfigured(monkeypatch):
    assert bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")["reason"] == "push_disabled"
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_BASE_URL", "https://bitbucket.example/")
    monkeypatch.setenv("BITBUCKET_PROJECT", "CONNECT")
    assert bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")["reason"] == "not_configured"
    monkeypatch.setenv("BITBUCKET_REPO", "connect-flows")
    assert bp._auth_url() == "https://bitbucket.example/scm/CONNECT/connect-flows.git"
    fake_token = "a/b+c"  # not a credential: checks percent-encoding of "/" and "+"
    authed = bp._auth_url("svc", fake_token)
    parsed = urlsplit(authed)
    assert (parsed.scheme, parsed.hostname, parsed.path) == ("https", "bitbucket.example", "/scm/CONNECT/connect-flows.git")
    assert (parsed.username, parsed.password) == ("svc", "a%2Fb%2Bc")
    assert bp._safe_url(authed) == "https://***@bitbucket.example/scm/CONNECT/connect-flows.git"


# --------------------------------------------------------------- error taxonomy
def test_captcha_lockout_is_never_retried(remote, monkeypatch, caplog):
    calls = _failing_push(monkeypatch, "Authentication failed: CAPTCHA required for this account")
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result["success"] is False
    assert result["error_type"] == "bitbucket_account_locked"
    assert len(calls) == 1
    assert "ACTION REQUIRED" in caplog.text


def test_captcha_checked_before_divergence(remote, monkeypatch):
    """A lockout message that ALSO says 'rejected' must not take the divergence path."""
    resets = []
    _failing_push(monkeypatch, "push rejected: account has been locked, captcha required")
    monkeypatch.setattr(bp, "_handle_divergence_and_retry_push", lambda *a: resets.append(1))
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result["error_type"] == "bitbucket_account_locked"
    assert resets == []


def test_divergence_resets_and_repushes(remote, monkeypatch):
    calls = _failing_push(monkeypatch, bp._PushRejectedError("Push of ref refs/heads/main failed: non-fast-forward"), 1)
    rebases = []
    real_rebase = bp._rebase_local_on_remote
    monkeypatch.setattr(bp, "_rebase_local_on_remote", lambda repo: rebases.append(1) or real_rebase(repo))
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result["success"] and len(calls) == 2 and rebases == [1]


def test_corrupt_clone_recloned_once(remote, monkeypatch):
    calls = []
    real = bp._get_or_clone_repo
    discarded = []
    monkeypatch.setattr(bp, "_discard_local_clone", lambda: discarded.append(1))

    def get_or_clone(url):
        calls.append(1)
        if len(calls) == 1:
            raise bp._CorruptCloneError("Error -3 while decompressing data: invalid stored block lengths")
        return real(url)

    monkeypatch.setattr(bp, "_get_or_clone_repo", get_or_clone)
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result["success"] and len(calls) == 2 and discarded == [1]


def test_real_clone_classifies_corruption_without_network(monkeypatch, tmp_path):
    """The real ``_get_or_clone_repo`` maps zlib damage to the retryable private error."""
    monkeypatch.setattr(porcelain, "clone", lambda *a, **k: (_ for _ in ()).throw(zlib.error("incorrect header check")))
    with pytest.raises(bp._CorruptCloneError):
        bp._get_or_clone_repo(f"file://{tmp_path}/nowhere.git")
    monkeypatch.setattr(
        bp,
        "_get_or_clone_repo",
        lambda url: (_ for _ in ()).throw(bp._CorruptCloneError("object header exceeds maximum size")),
    )
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_BASE_URL", f"file://{tmp_path}")
    monkeypatch.setenv("BITBUCKET_PROJECT", "p")
    monkeypatch.setenv("BITBUCKET_REPO", "r")
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result == {
        "success": False,
        "error_type": "bitbucket_corrupt_clone",
        "error": "object header exceeds maximum size",
    }


def test_unclassified_error_is_returned_not_raised(remote, monkeypatch):
    _failing_push(monkeypatch, RuntimeError("pre-receive hook declined"))
    result = bp.push_to_bitbucket("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")
    assert result["success"] is False and result["error_type"] == "bitbucket_error"


@pytest.mark.parametrize(
    "func,args",
    [
        (bp.push_to_bitbucket, ("contact_flow", "F", FLOW_PAYLOAD, IID, "dev01")),
        (bp.push_manifest_to_bitbucket, ([], "dev01", IID, "T")),
        (bp.delete_stale_from_bitbucket, ("contact_flow", ["x"], "dev01", IID, "T")),
    ],
)
def test_public_api_never_raises(func, args, monkeypatch):
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "true")
    monkeypatch.setenv("BITBUCKET_BASE_URL", "https://bitbucket.example")
    monkeypatch.setenv("BITBUCKET_PROJECT", "p")
    monkeypatch.setenv("BITBUCKET_REPO", "r")
    monkeypatch.setattr(bp, "_ensure_credentials", lambda: (_ for _ in ()).throw(KeyError("boom")))
    result = func(*args)
    assert isinstance(result, dict) and result["success"] is False


def test_error_classifiers():
    assert bp._is_captcha_lockout_error(bp.BitbucketAccountLockedError("x"))
    assert bp._is_corrupt_object_error(Exception("invalid object header"))
    assert bp._is_divergence_error(Exception("! [rejected] main -> main (non-fast-forward)"))
    assert not bp._is_divergence_error(bp._PushRejectedError("pre-receive hook declined"))
