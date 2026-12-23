# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
bitbucket_publisher.py — Contact Flow Exporter

Git-over-HTTPS publisher for exported Connect resources (dulwich).

Why dulwich and not the Bitbucket REST ``/browse/`` file-editor API: the file
editor is commonly disabled server-wide (``FileEditorDisabledException``, HTTP
409). The smart-HTTP pack protocol is what ``git push`` uses and is always on.

Design constraints:

* **Must never raise.** The public functions return ``{"success": bool, ...}``.
  A Git failure must never fail the S3 export, which is the system of record.
* **Lazy credentials.** Secrets Manager is only called on the first push, and
  at most once per container (``_credentials_loaded``).
* **VPC endpoint for Secrets Manager.** The secret's resource policy requires
  a non-null ``aws:sourceVpce``, which only holds when the request bypasses the
  corporate proxy - hence the explicit ``proxies={}`` client config.
* **Private CA.** dulwich's default urllib3 pool knows nothing about the
  corporate CA, so ``Urllib3HttpGitClient`` is patched to use a pool built from
  ``_build_ssl_context()`` and to inject HTTP Basic Auth.
* **Classified failure handling** (see ``_write_commit_push``): corrupt clone
  -> re-clone once (``_write_commit_push_with_reclone``); divergence ->
  ``_handle_divergence_and_retry_push`` (fetch, reset, re-apply, push once);
  CAPTCHA lockout -> never retry (retrying extends the lockout); anything else
  -> re-raise.
* **Credentials never logged.** The clone URL carries them
  (``_auth_url``); every log line uses ``_safe_url``.

Environment variables:
  BITBUCKET_BASE_URL          : e.g. https://bitbucket.example.com
  BITBUCKET_PROJECT           : project key (clone URL {base}/scm/{project}/{repo}.git)
  BITBUCKET_REPO              : repository slug
  BITBUCKET_BRANCH            : target branch (default ``main``)
  BITBUCKET_PUSH_ENABLED      : ``true``/``false`` master switch (default ``true``)
  BITBUCKET_AUTH_SECRET_NAME  : Secrets Manager secret (preferred credential source)
  BITBUCKET_USERNAME          : Basic-auth username (fallback pair, with BITBUCKET_PAT)
  BITBUCKET_PAT               : HTTP access token (fallback pair, with BITBUCKET_USERNAME)
  BITBUCKET_SSL_VERIFY        : CA file path | ``true`` (bundled CA, default) | ``false`` (break-glass)
  BITBUCKET_LOCAL_REPO_PATH   : clone dir; must resolve strictly under the temp dir
  BITBUCKET_GIT_AUTHOR        : ``Name <email>`` for commits
  MIRROR_DELETIONS            : gate for delete_stale_from_bitbucket (default ``true``)

Repository layout written by this module (consumed by the importer and the
pipeline; every document is a template schema v2 - see ``_extract_flow_content``):

  contact-flows/<Name>.json         one wrapped document per contact flow
  contact-flow-modules/<Name>.json  one wrapped document per flow module
  views/<Name>.json                 one wrapped document per view
  manifest.json                     per-type inventory written after a bulk export

File names derive from the resource name (``/`` -> ``-``, space -> ``_``) so a
rename in Connect shows up in Git as delete + add, which is exactly what the
importer needs to see.

Public interface (never raises):
  - push_to_bitbucket            : write {folder}/{Name}.json (wrapped format) and push
  - push_manifest_to_bitbucket   : write manifest.json (merged per resource type) and push
  - delete_stale_from_bitbucket  : remove files whose resource no longer exists
"""

import base64
import io
import json
import logging
import os
import shutil
import ssl
import tempfile
import urllib.request
import re
import zlib
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse, urlunparse

from arn_substitution import template_references
from connect_template import FOLDERS, SCHEMA_VERSION, STATUS_PUBLISHED, git_file_name

logger = logging.getLogger(__name__)

#: Resource type -> repository folder (the shared contract in ``connect_template``).
_FOLDERS: Dict[str, str] = dict(FOLDERS)
_MANIFEST_PATH = "manifest.json"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MAX_TRAILER_CHARS = 512
_DEFAULT_REPO_DIRNAME = "connect-export-repo"
_DEFAULT_AUTHOR = "Connect Flow Exporter <connect-flow-exporter@noreply.local>"
_BUNDLED_CA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs", "custom-ca-bundle.pem")
_FALSEY = ("false", "0", "no", "off")

_CORRUPT_MARKERS = (
    "object header exceeds maximum size",
    "invalid object header",
    "incorrect header check",
    "invalid stored block lengths",
    "error -3 while decompressing",
    "corrupt",
)
_DIVERGENCE_MARKERS = ("non-fast-forward", "rejected", "diverged", "fetch first")
_CAPTCHA_MARKERS = ("captcha required", "captcha", "account has been locked")


class _RedactedCredentials(dict):  # type: ignore[type-arg]
    """Credential cache whose repr/str never show the secret or the header.

    The values are kept in memory for the container's lifetime (one Secrets
    Manager call per container, the usual Lambda pattern). Redacting repr/str
    means an accidental ``logger.debug("%s", _CREDENTIALS)``, a traceback with
    locals, or an f-string can never print the token. The dict is never
    serialised or returned by this module.
    """

    _SENSITIVE = ("secret", "header")

    def __repr__(self) -> str:
        shown = {k: ("***" if k in self._SENSITIVE and v else v) for k, v in self.items()}
        return f"{type(self).__name__}({shown!r})"

    __str__ = __repr__


# Module-level state: reused within one invocation and across warm containers.
_REPO_CACHE: Dict[str, Any] = {"repo": None, "path": None, "url": None}
_CREDENTIALS: Dict[str, Optional[str]] = _RedactedCredentials({"username": None, "secret": None, "header": None})
_credentials_loaded = False
_HTTP_PATCHED = False


class BitbucketAccountLockedError(Exception):
    """Bitbucket demands a CAPTCHA for the service account. Never retried."""


class BitbucketConfigError(Exception):
    """Publisher is enabled but mis-configured (e.g. no credentials)."""


class _CorruptCloneError(Exception):
    """Private, retryable: the /tmp clone's object store is damaged."""


class _PushRejectedError(Exception):
    """The server rejected the ref update (reported via errstream, not raised by dulwich)."""


# ==========================================================================
# Paths, URLs, TLS
# ==========================================================================
def _sanitize_local_repo_path(raw: Optional[str]) -> str:
    """Return a clone path that is guaranteed to sit strictly under the temp dir.

    The path is later passed to ``shutil.rmtree``; an unsanitised env var such
    as ``/tmp/../etc`` would otherwise allow arbitrary directory deletion
    (CWE-23). The real path is resolved first so symlinks and ``..`` cannot
    escape; anything outside (or equal to) the temp dir falls back to the default.
    """
    tmp_root = os.path.realpath(tempfile.gettempdir())
    default = os.path.join(tmp_root, _DEFAULT_REPO_DIRNAME)
    if not raw or not str(raw).strip():
        return default
    resolved = os.path.realpath(str(raw).strip())
    if resolved == tmp_root or not resolved.startswith(tmp_root + os.sep):
        logger.warning("BITBUCKET_LOCAL_REPO_PATH %r resolves outside %s; using default %s", raw, tmp_root, default)
        return default
    return resolved


def _repo_path() -> str:
    """Local clone directory for this container (``BITBUCKET_LOCAL_REPO_PATH``, sanitised)."""
    return _sanitize_local_repo_path(os.environ.get("BITBUCKET_LOCAL_REPO_PATH"))


def _auth_url(username: Optional[str] = None, secret: Optional[str] = None) -> str:
    """Clone URL ``{BITBUCKET_BASE_URL}/scm/{project}/{repo}.git``, credentials embedded when given.

    Returns ``""`` when base URL, project or repository is unset - the
    publisher is then "not configured" rather than failing. The URL is never
    configured directly so it cannot drift from the project/repo variables.
    Credentials are percent-encoded: Bitbucket HTTP access tokens contain
    ``/`` and ``+``, which would otherwise corrupt the URL.
    """
    base_url = (os.environ.get("BITBUCKET_BASE_URL") or "").strip().rstrip("/")
    project = os.environ.get("BITBUCKET_PROJECT", "").strip()
    repo = os.environ.get("BITBUCKET_REPO", "").strip()
    if not (base_url and project and repo):
        return ""
    url = f"{base_url}/scm/{project}/{repo}.git"
    if not secret or not url.startswith(("http://", "https://")):
        return url
    parsed = urlparse(url)
    user = quote(username or "x-token-auth", safe="")
    netloc = f"{user}:{quote(secret, safe='')}@{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    return urlunparse(parsed._replace(netloc=netloc))


def _safe_url(url: str) -> str:
    """``url`` with any embedded credentials replaced by ``***`` - the only form ever logged."""
    if not url or "@" not in url:
        return url or ""
    parsed = urlparse(url)
    host = (parsed.hostname or "") + (f":{parsed.port}" if parsed.port else "")
    return urlunparse(parsed._replace(netloc=f"***@{host}"))


def _url_origin(url: str) -> Tuple[str, str, Optional[int]]:
    """``(scheme, host, port)`` of ``url`` with the default port filled in; credentials ignored."""
    parsed = urlparse(url or "")
    scheme = (parsed.scheme or "").lower()
    port = parsed.port or {"https": 443, "http": 80}.get(scheme)
    return scheme, (parsed.hostname or "").lower(), port

def _build_ssl_context() -> ssl.SSLContext:
    """TLS context for Bitbucket - tri-modal on ``BITBUCKET_SSL_VERIFY``.

    Resolved in this order so a CA path is never misread as a boolean:
    1. neither ``true`` nor ``false`` AND an existing file -> verify with that bundle;
    2. anything other than ``false`` (default) -> verify with the bundled
       ``certs/custom-ca-bundle.pem``; if the ZIP lacks it, WARN with the
       expected path and use the system CA store (never raise);
    3. ``false`` -> break-glass: no verification, WARNING on every call.
    """
    raw = os.environ.get("BITBUCKET_SSL_VERIFY", "true").strip()
    lowered = raw.lower()
    if lowered not in ("true", "false") and os.path.isfile(raw):
        logger.debug("Verifying Bitbucket TLS with custom CA bundle %s", raw)
        return ssl.create_default_context(cafile=raw)
    if lowered != "false":
        if os.path.isfile(_BUNDLED_CA):
            return ssl.create_default_context(cafile=_BUNDLED_CA)
        logger.warning("Bundled CA bundle not found at %s; falling back to the system CA store", _BUNDLED_CA)
        return ssl.create_default_context()
    import urllib3

    logger.warning(
        "BITBUCKET_SSL_VERIFY=false - TLS certificate verification is DISABLED for Bitbucket. "
        "This is an emergency break-glass setting only; restore it immediately."
    )
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    context = ssl.create_default_context()
    context.check_hostname = False  # NOSONAR python:S5527 - explicit break-glass only
    context.verify_mode = ssl.CERT_NONE  # NOSONAR python:S4830 - explicit break-glass only
    return context


# ==========================================================================
# Credentials
# ==========================================================================
def _load_credentials_from_secret(secret_name: str) -> Tuple[Optional[str], Optional[str]]:
    """``(username, secret)`` from Secrets Manager (``{"username","password"}``, ``{"token"}`` or raw).

    The client bypasses the proxy (``proxies={}``) so the call goes via the
    VPC endpoint and ``aws:sourceVpce`` is populated - the secret's resource
    policy denies anything else.
    """
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "secretsmanager",
        region_name=os.environ.get("AWS_REGION", "us-east-1"),
        config=Config(proxies={}, proxies_config={"proxy_use_forwarding_for_https": False}),
    )
    raw = client.get_secret_value(SecretId=secret_name).get("SecretString") or ""
    try:
        data = json.loads(raw)
    except ValueError:
        data = raw.strip()
    if isinstance(data, dict):
        return data.get("username") or data.get("user"), data.get("password") or data.get("token") or data.get("pat")
    return None, (str(data) or None)


def _resolve_credentials() -> Tuple[Optional[str], str]:
    """Credentials in order: the Secrets Manager secret, then ``BITBUCKET_USERNAME`` / ``BITBUCKET_PAT``.

    Raises ``BitbucketConfigError`` when neither yields a secret - the push is
    then reported as a configuration error, not retried.
    """
    username: Optional[str] = None
    secret: Optional[str] = None
    secret_name = os.environ.get("BITBUCKET_AUTH_SECRET_NAME", "").strip()
    if secret_name:
        username, secret = _load_credentials_from_secret(secret_name)
    if not secret:
        username = os.environ.get("BITBUCKET_USERNAME", "").strip() or None
        secret = os.environ.get("BITBUCKET_PAT", "").strip() or None
    username = username or os.environ.get("BITBUCKET_USERNAME", "").strip() or None
    if not secret:
        raise BitbucketConfigError(
            "No Bitbucket credentials: set BITBUCKET_AUTH_SECRET_NAME (preferred) or BITBUCKET_USERNAME + BITBUCKET_PAT"
        )
    return username, secret


def _ensure_credentials() -> Tuple[Optional[str], str]:
    """Credentials loaded lazily, at most once per container (``_credentials_loaded``).

    Only called on the first push, so an exporter with Git disabled never
    touches Secrets Manager. The HTTP ``Authorization`` header is derived here
    once and injected by the patched dulwich client.
    """
    global _credentials_loaded
    if _credentials_loaded and _CREDENTIALS.get("secret"):
        return _CREDENTIALS["username"], _CREDENTIALS["secret"]  # type: ignore[return-value]
    username, secret = _resolve_credentials()
    if username:
        header = "Basic " + base64.b64encode(f"{username}:{secret}".encode("utf-8")).decode("ascii")
    else:
        header = "Bearer " + secret  # bare HTTP access token
    _CREDENTIALS.update({"username": username, "secret": secret, "header": header})
    _credentials_loaded = True
    return username, secret


# ==========================================================================
# Error classification
# ==========================================================================
def _is_corrupt_object_error(exc: BaseException) -> bool:
    """Damaged loose object in a reused /tmp clone (frozen previous invocation)."""
    cause = exc.__cause__ or exc.__context__
    if isinstance(exc, (zlib.error, _CorruptCloneError)) or isinstance(cause, zlib.error):
        return True
    text = " ".join(str(e) for e in (exc, cause) if e is not None).lower()
    return any(marker in text for marker in _CORRUPT_MARKERS)


def _is_divergence_error(exc: BaseException) -> bool:
    """Remote branch moved since our clone (another invocation pushed first).

    Messages are inspected, never class names - a class called
    ``_PushRejectedError`` must not by itself look like a divergence.
    """
    if type(exc).__name__ == "DivergedBranches":
        return True
    cause = exc.__cause__ or exc.__context__
    text = " ".join(str(e) for e in (exc, cause) if e is not None).lower()
    return any(marker in text for marker in _DIVERGENCE_MARKERS)


def _is_captcha_lockout_error(exc: BaseException) -> bool:
    """CAPTCHA / locked account - only a human solving it in the web UI clears it."""
    if isinstance(exc, BitbucketAccountLockedError):
        return True
    cause = exc.__cause__ or exc.__context__
    text = " ".join(str(e) for e in (exc, cause) if e is not None).lower()
    return any(marker in text for marker in _CAPTCHA_MARKERS)


# ==========================================================================
# Repository operations
# ==========================================================================
def _discard_local_clone() -> None:
    """Delete the local clone; the path is re-sanitised so ``rmtree`` is confined to temp."""
    path = _repo_path()
    _REPO_CACHE.update({"repo": None, "path": None, "url": None})
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def _rebase_local_on_remote(repo: Any) -> None:
    """Fetch and hard-reset the local branch to the remote tip (our commits are re-applied after)."""
    from dulwich import porcelain

    branch = (os.environ.get("BITBUCKET_BRANCH", "main").strip() or "main").encode("utf-8")
    porcelain.fetch(repo, "origin", outstream=io.BytesIO(), errstream=io.BytesIO())
    remote_sha = repo.refs[b"refs/remotes/origin/" + branch]
    repo.refs[b"refs/heads/" + branch] = remote_sha
    porcelain.reset(repo, "hard", remote_sha)


def _get_or_clone_repo(url: str) -> Any:
    """Reuse the cached clone (reset to the remote tip) or clone fresh.

    The cache is reused only when URL and path match and the directory still
    exists - /tmp can be wiped between warm invocations. For HTTP remotes the
    dulwich client is patched once per container: ``__init__`` gets a pool
    carrying ``_build_ssl_context()`` (and the proxy unless NO_PROXY covers the
    host); ``_http_request`` injects the Authorization header and turns
    Bitbucket's CAPTCHA denial header into ``BitbucketAccountLockedError`` -
    dulwich would otherwise surface it as an anonymous, retry-looking 401/403.
    Errors that indicate a damaged object store raise ``_CorruptCloneError``.
    """
    global _HTTP_PATCHED
    from dulwich import porcelain

    if url.startswith(("http://", "https://")) and not _HTTP_PATCHED:
        import urllib3
        from dulwich import client as dclient
        from dulwich.errors import GitProtocolError, NotGitRepository

        original_init = dclient.Urllib3HttpGitClient.__init__

        def patched_init(self: Any, base_url: str, dumb: Any = None, pool_manager: Any = None, config: Any = None,
                         username: Any = None, password: Any = None, **kwargs: Any) -> None:  # fmt: skip
            # Credentials are only ever sent to the origin the client was created for.
            self._cfe_auth_origin = _url_origin(base_url)
            if pool_manager is None:
                context = _build_ssl_context()
                pool_kwargs: Dict[str, Any] = {
                    "headers": {"User-Agent": "connect-flow-exporter/dulwich"},
                    "ssl_context": context,
                    "cert_reqs": "CERT_NONE" if context.verify_mode == ssl.CERT_NONE else "CERT_REQUIRED",
                }
                if context.verify_mode == ssl.CERT_NONE:
                    pool_kwargs["assert_hostname"] = False
                host = urlparse(base_url).hostname or ""
                proxies = urllib.request.getproxies_environment()
                proxy = None
                if host and not urllib.request.proxy_bypass_environment(host):
                    proxy = proxies.get("https") if base_url.startswith("https") else proxies.get("http")
                pool_manager = (
                    urllib3.ProxyManager(proxy, **pool_kwargs) if proxy else urllib3.PoolManager(**pool_kwargs)
                )
            original_init(self, base_url, dumb=dumb, pool_manager=pool_manager, config=config,
                          username=username, password=password, **kwargs)  # fmt: skip

        def patched_http_request(
            self: Any,
            req_url: str,
            headers: Optional[Dict[str, str]] = None,
            data: Any = None,
            raise_for_status: bool = True,
        ) -> Any:
            req_headers = dict(self.pool_manager.headers)
            if headers is not None:
                req_headers.update(headers)
            req_headers["Pragma"] = "no-cache"
            # A redirect can move the client to another origin; never disclose the
            # Bitbucket credentials there (same rule as upstream dulwich >= 1.x).
            same_origin = _url_origin(req_url) == getattr(self, "_cfe_auth_origin", None)
            if not same_origin:
                for key in [k for k in req_headers if k.lower() == "authorization"]:
                    del req_headers[key]
            elif _CREDENTIALS.get("header") and not any(k.lower() == "authorization" for k in req_headers):
                req_headers["Authorization"] = _CREDENTIALS["header"]
            try:
                resp = self.pool_manager.request(
                    "GET" if data is None else "POST", req_url, headers=req_headers, body=data, preload_content=False
                )
            except urllib3.exceptions.HTTPError as exc:
                raise GitProtocolError(str(exc)) from exc
            if resp.status in (401, 403):
                reason = (resp.headers.get("X-Authentication-Denied-Reason") or "").lower()
                if any(marker in reason for marker in _CAPTCHA_MARKERS):
                    raise BitbucketAccountLockedError(f"HTTP {resp.status}: {reason}")
            if raise_for_status:
                if resp.status == 404:
                    raise NotGitRepository()
                if resp.status == 401:
                    raise dclient.HTTPUnauthorized(resp.headers.get("WWW-Authenticate"), req_url)
                if resp.status == 407:
                    raise dclient.HTTPProxyUnauthorized(resp.headers.get("Proxy-Authenticate"), req_url)
                if resp.status != 200:
                    raise GitProtocolError(f"unexpected http resp {resp.status} for {_safe_url(req_url)}")
            resp.content_type = resp.headers.get("Content-Type")
            resp_url = resp.geturl()
            resp.redirect_location = resp_url if resp_url != req_url else ""
            return resp, dclient._wrap_urllib3_exceptions(resp.read)

        dclient.Urllib3HttpGitClient.__init__ = patched_init
        dclient.Urllib3HttpGitClient._http_request = patched_http_request
        _HTTP_PATCHED = True

    path = _repo_path()
    branch = os.environ.get("BITBUCKET_BRANCH", "main").strip() or "main"
    try:
        repo = _REPO_CACHE.get("repo")
        if (
            repo is not None
            and _REPO_CACHE.get("url") == url
            and _REPO_CACHE.get("path") == path
            and os.path.isdir(path)
        ):
            _rebase_local_on_remote(repo)
            return repo
        _discard_local_clone()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        logger.info("Cloning %s (branch %s) into %s", _safe_url(url), branch, path)
        repo = porcelain.clone(url, path, branch=branch, errstream=io.BytesIO(), outstream=io.BytesIO())
        _REPO_CACHE.update({"repo": repo, "path": path, "url": url})
        return repo
    except BitbucketAccountLockedError:
        raise
    except Exception as exc:  # noqa: BLE001 - classified
        if _is_captcha_lockout_error(exc):
            raise BitbucketAccountLockedError(str(exc)) from exc
        if _is_corrupt_object_error(exc):
            raise _CorruptCloneError(str(exc)) from exc
        raise


def _handle_divergence_and_retry_push(repo: Any, mutate: Callable[[Any], List[str]], message: str) -> Dict[str, Any]:
    """Remote moved since our clone: reset to the remote tip, re-apply, commit and push ONCE.

    Re-applying (not merging) is correct because every change is a whole
    file the exporter owns; a second rejection is raised to the caller.
    """
    logger.warning("Push rejected as diverged; resetting to remote and re-applying the change")
    _rebase_local_on_remote(repo)
    changed = mutate(repo)
    if not changed:
        return {"success": True, "changed": False, "files": [], "rebased": True}
    return _write_commit_push(repo, mutate, message, changed=changed, allow_divergence_retry=False)


def _write_commit_push(
    repo: Any,
    mutate: Callable[[Any], List[str]],
    message: str,
    changed: Optional[List[str]] = None,
    allow_divergence_retry: bool = True,
) -> Dict[str, Any]:
    """Apply ``mutate``, commit and push, with the classified error taxonomy.

    The CAPTCHA check deliberately precedes the divergence check: a lockout
    response can contain "rejected", and treating it as divergence would
    retry the push and extend the lockout. dulwich reports per-ref rejections
    only on ``errstream`` (it does not raise), so the stream is inspected.
    """
    from dulwich import porcelain

    author = (os.environ.get("BITBUCKET_GIT_AUTHOR", "").strip() or _DEFAULT_AUTHOR).encode("utf-8")
    branch = (os.environ.get("BITBUCKET_BRANCH", "main").strip() or "main").encode("utf-8")
    try:
        changed = mutate(repo) if changed is None else changed
        if not changed:
            return {"success": True, "changed": False, "files": []}
        sha = porcelain.commit(repo, message=message.encode("utf-8"), author=author, committer=author)
        try:
            err = io.BytesIO()
            ref = b"refs/heads/" + branch
            porcelain.push(repo, "origin", refspecs=[ref + b":" + ref], outstream=io.BytesIO(), errstream=err)
            text = err.getvalue().decode("utf-8", errors="replace")
            if "push of ref" in text.lower() and "failed" in text.lower():
                raise _PushRejectedError(text.strip())
        except BitbucketAccountLockedError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            if _is_captcha_lockout_error(exc):
                raise BitbucketAccountLockedError(str(exc)) from exc
            if not (allow_divergence_retry and _is_divergence_error(exc)):
                raise
            return _handle_divergence_and_retry_push(repo, mutate, message)
        commit = sha.decode("ascii") if isinstance(sha, bytes) else str(sha)
        return {"success": True, "changed": True, "commit": commit, "files": changed}
    except (BitbucketAccountLockedError, _CorruptCloneError):
        raise
    except Exception as exc:  # noqa: BLE001 - classified below
        if _is_captcha_lockout_error(exc):
            raise BitbucketAccountLockedError(str(exc)) from exc
        if _is_corrupt_object_error(exc):
            raise _CorruptCloneError(str(exc)) from exc
        raise


def _write_commit_push_with_reclone(url: str, mutate: Callable[[Any], List[str]], message: str) -> Dict[str, Any]:
    """Clone/reuse, then ``_write_commit_push``; on corruption delete the clone and retry ONCE.

    Lambda /tmp survives on warm containers, so a half-written loose object
    from a frozen invocation is a real, recurring failure - only a re-clone
    fixes it. A second corruption is raised (and reported by the caller).
    """
    for attempt in (1, 2):
        try:
            return _write_commit_push(_get_or_clone_repo(url), mutate, message)
        except _CorruptCloneError as exc:
            if attempt == 2:
                raise
            logger.warning("Local clone corrupt (%s); deleting %s and re-cloning", exc, _repo_path())
            _discard_local_clone()
    raise RuntimeError("unreachable")  # pragma: no cover


def _extract_flow_content(resource_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build the wrapped Git document (template schema v2, the exporter/importer/pipeline contract).

    ``type`` is the SPECIFIC ContactFlowType for flows - importing an
    AGENT_HOLD flow as CONTACT_FLOW fails. ``status`` is Connect's status of
    the exported content (``SAVED`` = never published), which the importer
    and the pipeline use to refuse drafts. ``references`` is the decoded list
    of placeholders, taken from the payload or derived from its content.
    Module ``module_settings`` and ``external_invocation_configuration`` live
    OUTSIDE Content and are only emitted for modules, and only when present.
    """
    if resource_type == "contact_flow_module":
        flow_type = "CONTACT_FLOW_MODULE"
    elif resource_type == "view":
        flow_type = "VIEW"
    else:
        flow_type = payload.get("contact_flow_type") or payload.get("type") or "CONTACT_FLOW"
    settings = payload.get("module_settings") if resource_type == "contact_flow_module" else None
    references = payload.get("references")
    if not isinstance(references, dict):
        references = template_references(payload.get("content"), settings)
    wrapped: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "resource_name": payload.get("resource_name"),
        "resource_type": resource_type,
        "type": flow_type,
        "status": payload.get("status") or STATUS_PUBLISHED,
        "description": payload.get("description") or "",
        "references": references,
        "content": payload.get("content"),
    }
    if resource_type == "contact_flow_module":
        if settings not in (None, ""):
            wrapped["module_settings"] = settings
        if payload.get("external_invocation_configuration") not in (None, {}):
            wrapped["external_invocation_configuration"] = payload["external_invocation_configuration"]
    return wrapped


def _is_mirror_deletable(path: str) -> bool:
    """True only for ``<contact-flows|contact-flow-modules|views>/<file>.json`` - the files the exporter writes.

    Humans commit release manifests (``releases/*.json``) and other files to
    the same repository. Whatever a listing returns - a nested path, ``..``,
    a hidden file, ``manifest.json`` - deletion mirroring can never reach
    anything else. Shared by both publishers.
    """
    parts = path.split("/")
    return (
        len(parts) == 2
        and parts[0] in _FOLDERS.values()
        and parts[1].endswith(".json")
        and not parts[1].startswith(".")
        and parts[1] != _MANIFEST_PATH
        and "\\" not in parts[1]
    )


def _trailer_value(value: Any) -> Optional[str]:
    """``value`` made safe for a commit-message trailer, or None when empty.

    The values come from the CloudTrail event (untrusted input): control
    characters are removed so a value can never start a new trailer or
    paragraph, and the length is capped.
    """
    if not isinstance(value, str):
        return None
    cleaned = _CONTROL_CHARS.sub("", value).strip()
    return cleaned[:_MAX_TRAILER_CHARS] or None


def _export_commit_message(
    resource_type: str, flow_name: str, payload: Dict[str, Any], env_name: str, instance_id: str
) -> str:
    """Commit message of a single-resource export: subject plus ``Changed-by`` / ``Event-id`` trailers.

    The trailers put the human author and the CloudTrail event into ``git log``
    (``git log --format='%(trailers:key=Changed-by)'``). Only the trailers the
    payload carries are written - bulk exports have no author, so none.
    Shared by both publishers so their history reads the same.
    """
    subject = f"export({resource_type}): {flow_name} [{env_name}/{instance_id}]"
    trailers = [
        f"{label}: {value}"
        for label, value in (
            ("Changed-by", _trailer_value(payload.get("changed_by"))),
            ("Event-id", _trailer_value(payload.get("source_event_id"))),
        )
        if value
    ]
    return subject + ("\n\n" + "\n".join(trailers) if trailers else "")


# ==========================================================================
# Public API (never raises)
# ==========================================================================
def push_to_bitbucket(
    resource_type: str, flow_name: str, payload: Dict[str, Any], instance_id: str, env_name: str
) -> Dict[str, Any]:
    """Write one exported resource to ``{folder}/{name}.json`` and push. Never raises.

    Returns one of:

    * ``{"success": True, "changed": True, "commit": <sha>, "files": [...], "path": ...}``
    * ``{"success": True, "changed": False, "files": [], "path": ...}`` - the
      file in Git is byte-identical, so no empty commit is created (a console
      "Save" without edits fires the same CloudTrail event as a real change);
    * ``{"success": False, "skipped": True, "reason": "push_disabled" | "not_configured"}``;
    * ``{"success": False, "error_type": ..., "error": ...}`` where
      ``error_type`` is ``bitbucket_account_locked``, ``bitbucket_config``,
      ``bitbucket_corrupt_clone``, ``bitbucket_diverged`` or ``bitbucket_error``.

    The caller logs the result and carries on - the S3 object is already
    written by the time this runs.
    """
    try:
        if os.environ.get("BITBUCKET_PUSH_ENABLED", "true").strip().lower() in _FALSEY:
            logger.info("Bitbucket push skipped: push_disabled")
            return {"success": False, "skipped": True, "reason": "push_disabled"}
        if not _auth_url():
            logger.info("Bitbucket push skipped: not_configured")
            return {"success": False, "skipped": True, "reason": "not_configured"}
        folder = _FOLDERS.get(resource_type)
        if folder is None:
            raise ValueError(f"Unsupported resource_type for Git: {resource_type}")
        path = f"{folder}/{git_file_name(flow_name)}"
        document = _extract_flow_content(resource_type, payload)

        def stage(repo: Any) -> List[str]:
            from dulwich import porcelain

            abs_path = os.path.join(repo.path, path)
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            with open(abs_path, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            porcelain.add(repo, paths=[abs_path])
            staged = porcelain.status(repo).staged
            return [
                p.decode() if isinstance(p, bytes) else str(p) for k in ("add", "modify") for p in staged.get(k, [])
            ]

        url = _auth_url(*_ensure_credentials()) if _auth_url().startswith(("http://", "https://")) else _auth_url()
        message = _export_commit_message(resource_type, flow_name, payload, env_name, instance_id)
        result = _write_commit_push_with_reclone(url, stage, message)
        result["path"] = path
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        if _is_captcha_lockout_error(exc):
            logger.error(
                "ACTION REQUIRED: Bitbucket has locked the service account behind a CAPTCHA (%s). "
                "Pushes will keep failing until a human logs in to %s and solves it. Not retried; "
                "S3 exports are unaffected.",
                exc,
                os.environ.get("BITBUCKET_BASE_URL"),
            )
            return {"success": False, "error_type": "bitbucket_account_locked", "error": str(exc)}
        if isinstance(exc, BitbucketConfigError):
            error_type = "bitbucket_config"
        elif _is_corrupt_object_error(exc):
            error_type = "bitbucket_corrupt_clone"
        elif _is_divergence_error(exc):
            error_type = "bitbucket_diverged"
        else:
            error_type = "bitbucket_error"
        logger.error("Bitbucket push failed (%s): %s", error_type, exc, exc_info=True)
        return {"success": False, "error_type": error_type, "error": str(exc)}


def push_manifest_to_bitbucket(
    exported_flows: List[Dict[str, Any]], env_name: str, instance_id: str, timestamp: str
) -> Dict[str, Any]:
    """Write ``manifest.json`` (merged per resource_type) and push. Never raises.

    Each bulk run replaces only its own resource type's section, so a flow
    bulk export does not erase the modules section written by an earlier run.

    Manifest shape::

        {"generated_at": <timestamp>, "env": <env>, "instance_id": <id>,
         "counts": {<resource_type>: <n>},
         "resources": {<resource_type>: [{"resource_name", "file", ...}]}}

    Entries are sorted by name so two bulk runs over an unchanged instance
    produce an identical manifest and therefore no commit.
    """
    try:
        if os.environ.get("BITBUCKET_PUSH_ENABLED", "true").strip().lower() in _FALSEY:
            return {"success": False, "skipped": True, "reason": "push_disabled"}
        if not _auth_url():
            return {"success": False, "skipped": True, "reason": "not_configured"}
        by_type: Dict[str, List[Dict[str, Any]]] = {}
        for item in exported_flows:
            rtype = item.get("resource_type", "contact_flow")
            entry = dict(item)
            entry.setdefault("file", f"{_FOLDERS.get(rtype, rtype)}/{git_file_name(item.get('resource_name'))}")
            by_type.setdefault(rtype, []).append(entry)

        def stage(repo: Any) -> List[str]:
            from dulwich import porcelain

            manifest_path = os.path.join(repo.path, _MANIFEST_PATH)
            existing: Dict[str, Any] = {}
            if os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, "r", encoding="utf-8") as handle:
                        existing = json.load(handle)
                except (OSError, ValueError):
                    existing = {}
            resources = existing.get("resources") if isinstance(existing.get("resources"), dict) else {}
            for rtype, entries in by_type.items():
                resources[rtype] = sorted(entries, key=lambda e: str(e.get("resource_name")))
            manifest = {
                "generated_at": timestamp,
                "env": env_name,
                "instance_id": instance_id,
                "counts": {k: len(v) for k, v in resources.items()},
                "resources": resources,
            }
            with open(manifest_path, "w", encoding="utf-8") as handle:
                json.dump(manifest, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
            porcelain.add(repo, paths=[manifest_path])
            staged = porcelain.status(repo).staged
            return [
                p.decode() if isinstance(p, bytes) else str(p) for k in ("add", "modify") for p in staged.get(k, [])
            ]

        url = _auth_url(*_ensure_credentials()) if _auth_url().startswith(("http://", "https://")) else _auth_url()
        message = f"manifest: {len(exported_flows)} resource(s) [{env_name}/{instance_id}] {timestamp}"
        result = _write_commit_push_with_reclone(url, stage, message)
        result["path"] = _MANIFEST_PATH
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        if _is_captcha_lockout_error(exc):
            logger.error("ACTION REQUIRED: Bitbucket account locked behind a CAPTCHA (%s); manifest not pushed", exc)
            return {"success": False, "error_type": "bitbucket_account_locked", "error": str(exc)}
        logger.error("Bitbucket manifest push failed: %s", exc, exc_info=True)
        return {"success": False, "error_type": "bitbucket_error", "error": str(exc)}


def delete_stale_from_bitbucket(
    resource_type: str, kept_flow_names: List[str], env_name: str, instance_id: str, timestamp: str
) -> Dict[str, Any]:
    """Mirror deletions: remove files whose resource no longer exists. Never raises.

    Guards: gated by ``MIRROR_DELETIONS``; refuses an empty kept list (an empty
    listing is far more likely an API/permission failure than an empty
    instance, and acting on it would wipe the folder); touches one folder only,
    and only plain ``<folder>/<file>.json`` files in it (``_is_mirror_deletable``).

    ``kept_flow_names`` must include resources whose export *failed* in the
    same bulk run: a failure is not evidence the resource was deleted, and
    pruning its file would lose the last good copy.

    Returns the push result plus ``deleted`` - the repo-relative paths
    removed (empty when nothing was stale).
    """
    if os.environ.get("MIRROR_DELETIONS", "true").strip().lower() in _FALSEY:
        return {"success": True, "skipped": True, "reason": "mirror_deletions_disabled", "deleted": []}
    if not kept_flow_names:
        logger.warning("Refusing to mirror deletions for %s: kept-names list is empty", resource_type)
        return {"success": True, "skipped": True, "reason": "empty_kept_list", "deleted": []}
    folder = _FOLDERS.get(resource_type)
    if folder is None:
        return {"success": False, "skipped": True, "reason": "unsupported_resource_type", "deleted": []}
    try:
        if os.environ.get("BITBUCKET_PUSH_ENABLED", "true").strip().lower() in _FALSEY:
            return {"success": False, "skipped": True, "deleted": [], "reason": "push_disabled"}
        if not _auth_url():
            return {"success": False, "skipped": True, "deleted": [], "reason": "not_configured"}
        kept_files = {git_file_name(name) for name in kept_flow_names}
        removed: List[str] = []

        def stage(repo: Any) -> List[str]:
            from dulwich import porcelain

            removed.clear()
            folder_path = os.path.join(repo.path, folder)
            # A folder that is a symlink (or resolves elsewhere) could lead to files humans own.
            if os.path.islink(folder_path) or os.path.realpath(folder_path) != os.path.join(
                os.path.realpath(repo.path), folder
            ):
                logger.warning("Refusing to mirror deletions: %s is not a plain folder of the clone", folder)
                return []
            existing = (
                sorted(
                    n
                    for n in os.listdir(folder_path)
                    if _is_mirror_deletable(f"{folder}/{n}")
                    and os.path.isfile(os.path.join(folder_path, n))
                    and not os.path.islink(os.path.join(folder_path, n))
                )
                if os.path.isdir(folder_path)
                else []
            )
            stale = [name for name in existing if name not in kept_files]
            if not stale:
                return []
            porcelain.remove(repo, paths=[os.path.join(folder_path, name) for name in stale])
            removed.extend(f"{folder}/{name}" for name in stale)
            return list(removed)

        url = _auth_url(*_ensure_credentials()) if _auth_url().startswith(("http://", "https://")) else _auth_url()
        message = f"mirror deletions({resource_type}) [{env_name}/{instance_id}] {timestamp}"
        result = _write_commit_push_with_reclone(url, stage, message)
        result["deleted"] = list(removed)
        if removed:
            logger.info("Mirrored %s deletion(s) in %s: %s", len(removed), folder, removed)
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        if _is_captcha_lockout_error(exc):
            logger.error("ACTION REQUIRED: Bitbucket account locked behind a CAPTCHA (%s); deletions not mirrored", exc)
            return {"success": False, "error_type": "bitbucket_account_locked", "error": str(exc), "deleted": []}
        logger.error("Bitbucket deletion mirroring failed: %s", exc, exc_info=True)
        return {"success": False, "error_type": "bitbucket_error", "error": str(exc), "deleted": []}
