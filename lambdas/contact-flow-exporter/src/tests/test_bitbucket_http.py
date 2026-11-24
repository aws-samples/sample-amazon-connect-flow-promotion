# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_bitbucket_http.py — The patched dulwich HTTP client against a real Git server

``test_bitbucket_publisher.py`` patches at the clone boundary, so the HTTP layer
(``_get_or_clone_repo``'s patched ``Urllib3HttpGitClient``) never runs there.
These tests start dulwich's own smart-HTTP server on 127.0.0.1 and push through
the real code path.

Regressions locked down: the patched ``_http_request`` must accept dulwich's
``raise_for_status`` keyword (dulwich >= 1.x passes it); the Authorization
header must reach the configured Bitbucket origin but NEVER another origin a
redirect points to; and no error, log line or result may contain the token.
"""

import base64
import io
import logging
import os
import threading
from typing import Any, Dict, List
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import pytest
from dulwich import porcelain
from dulwich.repo import Repo
from dulwich.server import DictBackend
from dulwich.web import make_wsgi_chain

import bitbucket_publisher as bp

USER, TOKEN = "svc", "s3cr3t/tok+en"  # pragma: allowlist secret - fake value for a local test server
FLOW = {
    "resource_name": "Main IVR",
    "resource_type": "contact_flow",
    "contact_flow_type": "CONTACT_FLOW",
    "description": "",
    "content": {"Version": "2019-10-30", "Actions": []},
    "arn_substitutions": {},
}


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args: Any) -> None:  # keep pytest output clean
        pass


def _serve(app: Any) -> Any:
    server = make_server("127.0.0.1", 0, app, server_class=WSGIServer, handler_class=_QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _bare_repo(path: str) -> Repo:
    """Bare repo with one commit on ``main``."""
    bare = Repo.init_bare(path, mkdir=True)
    seed = path + "-seed"
    porcelain.init(seed)
    with open(os.path.join(seed, "README.md"), "w", encoding="utf-8") as handle:
        handle.write("seed\n")
    porcelain.add(seed, paths=[os.path.join(seed, "README.md")])
    porcelain.commit(seed, message=b"seed", author=b"t <t@t>", committer=b"t <t@t>")
    porcelain.push(seed, path, refspecs=[b"refs/heads/master:refs/heads/main"],
                   outstream=io.BytesIO(), errstream=io.BytesIO())  # fmt: skip
    bare.refs.set_symbolic_ref(b"HEAD", b"refs/heads/main")
    return bare


def _git_app(bare: Repo, seen: List[Dict[str, str]], require_auth: bool) -> Any:
    git = make_wsgi_chain(DictBackend({"/scm/proj/repo.git": bare}))
    expected = "Basic " + base64.b64encode(f"{USER}:{TOKEN}".encode()).decode()

    def app(environ: Dict[str, Any], start_response: Any) -> Any:
        seen.append({"path": environ.get("PATH_INFO", ""), "auth": environ.get("HTTP_AUTHORIZATION", "")})
        if require_auth and environ.get("HTTP_AUTHORIZATION") != expected:
            start_response("401 Unauthorized", [("WWW-Authenticate", 'Basic realm="git"')])
            return [b""]
        return git(environ, start_response)

    return app


@pytest.fixture
def http_env(tmp_path, monkeypatch):
    """Exporter configured for a local Git server; clone cache and credentials reset."""
    monkeypatch.setattr(bp, "_HTTP_PATCHED", False)
    monkeypatch.setattr(bp, "_credentials_loaded", False)
    monkeypatch.setitem(bp._CREDENTIALS, "header", None)
    monkeypatch.setitem(bp._CREDENTIALS, "secret", None)
    monkeypatch.setitem(bp._CREDENTIALS, "username", None)
    bp._REPO_CACHE.update({"repo": None, "path": None, "url": None})
    from dulwich import client as dclient

    monkeypatch.setattr(dclient.Urllib3HttpGitClient, "__init__", dclient.Urllib3HttpGitClient.__init__)
    monkeypatch.setattr(dclient.Urllib3HttpGitClient, "_http_request", dclient.Urllib3HttpGitClient._http_request)
    for key, value in {
        "BITBUCKET_PUSH_ENABLED": "true",
        "BITBUCKET_PROJECT": "proj",
        "BITBUCKET_REPO": "repo",
        "BITBUCKET_BRANCH": "main",
        "BITBUCKET_USERNAME": USER,
        "BITBUCKET_PAT": TOKEN,
        "BITBUCKET_LOCAL_REPO_PATH": os.path.join(bp.tempfile.gettempdir(), f"bb-http-{os.getpid()}-{id(tmp_path)}"),
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("BITBUCKET_AUTH_SECRET_NAME", raising=False)
    for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(proxy, raising=False)
    yield tmp_path
    bp._discard_local_clone()


def test_push_over_http_sends_credentials_to_configured_origin(http_env):
    seen: List[Dict[str, str]] = []
    bare = _bare_repo(str(http_env / "origin.git"))
    server = _serve(_git_app(bare, seen, require_auth=True))
    try:
        os.environ["BITBUCKET_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        result = bp.push_to_bitbucket("contact_flow", "Main IVR", FLOW, "iid", "dev01")
    finally:
        server.shutdown()
    assert result["success"] is True and result["changed"] is True, result
    assert b"refs/heads/main" in bare.refs.keys()
    tree = bare[bare[bare.refs[b"refs/heads/main"]].tree]
    assert b"contact-flows" in [entry.path for entry in tree.items()]
    assert seen and all(request["auth"].startswith("Basic ") for request in seen)


def test_redirect_to_other_origin_never_receives_credentials(http_env):
    """Origin A redirects to origin B (another port = another origin); B must see no Authorization."""
    seen_b: List[Dict[str, str]] = []
    bare = _bare_repo(str(http_env / "origin.git"))
    server_b = _serve(_git_app(bare, seen_b, require_auth=False))

    def redirect_app(environ: Dict[str, Any], start_response: Any) -> Any:
        target = f"http://127.0.0.1:{server_b.server_port}{environ.get('PATH_INFO', '')}"
        if environ.get("QUERY_STRING"):
            target += "?" + environ["QUERY_STRING"]
        start_response("302 Found", [("Location", target)])
        return [b""]

    server_a = _serve(redirect_app)
    try:
        os.environ["BITBUCKET_BASE_URL"] = f"http://127.0.0.1:{server_a.server_port}"
        bp.push_to_bitbucket("contact_flow", "Main IVR", FLOW, "iid", "dev01")
    finally:
        server_a.shutdown()
        server_b.shutdown()
    assert seen_b, "the redirect target was never contacted"
    assert all(request["auth"] == "" for request in seen_b), seen_b


def test_rejected_credentials_never_leak_token(http_env, caplog):
    seen: List[Dict[str, str]] = []
    bare = _bare_repo(str(http_env / "origin.git"))
    server = _serve(_git_app(bare, seen, require_auth=True))
    os.environ["BITBUCKET_PAT"] = "wrong/" + TOKEN
    try:
        os.environ["BITBUCKET_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        with caplog.at_level(logging.DEBUG):
            result = bp.push_to_bitbucket("contact_flow", "Main IVR", FLOW, "iid", "dev01")
    finally:
        server.shutdown()
    assert result["success"] is False
    leaked = [TOKEN, "wrong/" + TOKEN, "wrong%2F", "s3cr3t"]
    blob = repr(result) + caplog.text
    assert not any(secret in blob for secret in leaked), blob


def test_http_request_accepts_raise_for_status_keyword(http_env):
    """dulwich >= 1.x calls ``_http_request(..., raise_for_status=False)`` during discovery."""
    seen: List[Dict[str, str]] = []
    bare = _bare_repo(str(http_env / "origin.git"))
    server = _serve(_git_app(bare, seen, require_auth=False))
    try:
        os.environ["BITBUCKET_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        bp._get_or_clone_repo(bp._auth_url())  # applies the patch
        from dulwich import client as dclient

        client = dclient.Urllib3HttpGitClient(f"http://127.0.0.1:{server.server_port}/scm/proj/repo.git")
        resp, _ = client._http_request(
            f"http://127.0.0.1:{server.server_port}/scm/proj/missing.git/info/refs", raise_for_status=False
        )
        assert resp.status == 404
    finally:
        server.shutdown()


def test_url_origin_normalises_default_ports_and_ignores_credentials():
    userinfo = "u:p"  # fake
    assert bp._url_origin(f"https://{userinfo}@Git.Example.com/scm/x.git") == ("https", "git.example.com", 443)
    assert bp._url_origin("https://git.example.com:443/x") == bp._url_origin("https://git.example.com/y")
    assert bp._url_origin("https://git.example.com:8443/x") != bp._url_origin("https://git.example.com/x")
    assert bp._url_origin("http://git.example.com/x") != bp._url_origin("https://git.example.com/x")
