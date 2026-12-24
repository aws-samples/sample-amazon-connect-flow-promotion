# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
codecommit_publisher.py — Contact Flow Exporter

AWS-native Git publisher for exported Connect resources: writes to an AWS
CodeCommit repository through the CodeCommit API. It is the counterpart of
``bitbucket_publisher`` (same public functions, same repository layout, same
"wrapped" document) so a repository populated by either publisher feeds the
same promotion pipeline and importer. Both can be enabled at once.

Why the CodeCommit API and not a Git client: the Lambda's IAM role is the only
credential - no secrets, no proxy/CA handling, no clone in /tmp - and a write
is a single API call.

Design constraints (same as ``bitbucket_publisher``):

* **Must never raise.** The public functions return ``{"success": bool, ...}``.
  A Git failure must never fail the S3 export, which is the system of record.
* **No empty commits.** If the file in the branch is byte-identical nothing is
  committed (a console "Save" without edits fires the same CloudTrail event as
  a real change).
* **Concurrent writers.** CodeCommit rejects a commit whose parent is no longer
  the branch head; the write is retried against the new head.
* **Classified failure handling**: a missing repository is a configuration
  error (``codecommit_config``); anything else is ``codecommit_error``.

Environment variables:
  CODECOMMIT_REPOSITORY   : repository name; unset = publisher disabled ("not_configured")
  CODECOMMIT_BRANCH       : branch to write (default ``main``)
  CODECOMMIT_PUSH_ENABLED : ``true``/``false`` master switch (default ``true``)
  CODECOMMIT_GIT_AUTHOR   : ``Name <email>`` for commits (default the Bitbucket publisher's)
  MIRROR_DELETIONS        : gate for delete_stale_from_codecommit (default ``true``)

Repository layout (shared with ``bitbucket_publisher``, imported from it so the two cannot drift):

  contact-flows/<Name>.json         one wrapped document per contact flow
  contact-flow-modules/<Name>.json  one wrapped document per flow module
  views/<Name>.json                 one wrapped document per view
  manifest.json                     per-type inventory written after a bulk export

Public interface (never raises):
  - push_to_codecommit           : write {folder}/{Name}.json (wrapped format)
  - push_manifest_to_codecommit  : write manifest.json (merged per resource type)
  - delete_stale_from_codecommit : remove files whose resource no longer exists
"""

import json
import logging
import os
import re
import secrets
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from bitbucket_publisher import (
    _DEFAULT_AUTHOR,
    _FALSEY,
    _FOLDERS,
    _MANIFEST_PATH,
    _export_commit_message,
    _extract_flow_content,
    _is_mirror_deletable,
)
from connect_template import git_file_name

logger = logging.getLogger(__name__)
#: Retry jitter only (not security-sensitive). SystemRandom so no scanner has to be told that.
_JITTER = secrets.SystemRandom()

_MAX_ATTEMPTS = 6
_RETRYABLE = ("ParentCommitIdOutdatedException", "ConcurrentReferenceUpdateException")
_DELETE_BATCH = 100  # CreateCommit accepts at most 100 deleteFiles entries

_client: Any = None


class CodeCommitConfigError(Exception):
    """The repository is not usable (does not exist / not configured)."""


# ==========================================================================
# Plumbing
# ==========================================================================
def _get_client() -> Any:
    """Lazy boto3 CodeCommit client (one per container)."""
    global _client
    if _client is None:
        import boto3

        _client = boto3.client("codecommit")
    return _client


def _error_code(exc: BaseException) -> str:
    """AWS error code of a botocore ClientError ('' for anything else)."""
    return str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))


def _settings() -> Optional[Tuple[str, str]]:
    """``(repository, branch)`` when enabled and configured, else None."""
    if os.environ.get("CODECOMMIT_PUSH_ENABLED", "true").strip().lower() in _FALSEY:
        return None
    repository = os.environ.get("CODECOMMIT_REPOSITORY", "").strip()
    if not repository:
        return None
    return repository, (os.environ.get("CODECOMMIT_BRANCH", "main").strip() or "main")


def _skip_reason() -> str:
    """Why `_settings()` is None: ``push_disabled`` or ``not_configured``."""
    if os.environ.get("CODECOMMIT_PUSH_ENABLED", "true").strip().lower() in _FALSEY:
        return "push_disabled"
    return "not_configured"


def _author() -> Tuple[str, str]:
    """``(name, email)`` parsed from ``Name <email>``."""
    raw = os.environ.get("CODECOMMIT_GIT_AUTHOR") or os.environ.get("BITBUCKET_GIT_AUTHOR") or _DEFAULT_AUTHOR
    match = re.match(r"^\s*(.*?)\s*<([^>]+)>\s*$", raw)
    return (match.group(1) or "connect-flow-exporter", match.group(2)) if match else (raw.strip(), "noreply@localhost")


def _head(client: Any, repository: str, branch: str) -> Optional[str]:
    """Commit ID at the head of ``branch``; None while the repository is empty."""
    try:
        return client.get_branch(repositoryName=repository, branchName=branch)["branch"]["commitId"]
    except Exception as exc:  # noqa: BLE001
        code = _error_code(exc)
        if code == "BranchDoesNotExistException":
            return None
        if code == "RepositoryDoesNotExistException":
            raise CodeCommitConfigError(f"CodeCommit repository {repository!r} does not exist") from exc
        raise


def _read(client: Any, repository: str, commit_id: Optional[str], path: str) -> Optional[bytes]:
    """File content at ``commit_id`` (None when the file or the commit does not exist yet)."""
    if commit_id is None:
        return None
    try:
        return client.get_file(repositoryName=repository, commitSpecifier=commit_id, filePath=path)["fileContent"]
    except Exception as exc:  # noqa: BLE001
        if _error_code(exc) == "FileDoesNotExistException":
            return None
        raise


def _with_head(repository: str, branch: str, operation: Callable[[Any, Optional[str]], Dict[str, Any]]) -> Dict[str, Any]:
    """Run ``operation(client, head_commit_id)``; retry when the branch moves underneath it.

    The operation returns the result dict (``changed`` False = nothing to commit).
    """
    client = _get_client()
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        head = _head(client, repository, branch)
        try:
            return operation(client, head)
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            if code in ("SameFileContentException", "NoChangeException"):
                return {"success": True, "changed": False}
            if code in _RETRYABLE and attempt < _MAX_ATTEMPTS:
                logger.warning("CodeCommit: branch moved (%s), retry %s/%s", code, attempt, _MAX_ATTEMPTS)
                time.sleep(_JITTER.uniform(0.2, 0.8) * attempt)
                continue
            raise
    return {"success": False, "error_type": "codecommit_error", "error": "branch kept moving; gave up"}


def _put_file(repository: str, branch: str, path: str, body: bytes, message: str) -> Dict[str, Any]:
    """Create/update one file unless it is byte-identical. Returns ``{success, changed, commit?}``."""
    name, email = _author()

    def operation(client: Any, head: Optional[str]) -> Dict[str, Any]:
        if _read(client, repository, head, path) == body:
            return {"success": True, "changed": False}
        kwargs: Dict[str, Any] = {
            "repositoryName": repository,
            "branchName": branch,
            "fileContent": body,
            "filePath": path,
            "commitMessage": message,
            "name": name,
            "email": email,
        }
        if head is not None:
            kwargs["parentCommitId"] = head
        result = client.put_file(**kwargs)
        return {"success": True, "changed": True, "commit": result.get("commitId")}

    return _with_head(repository, branch, operation)


def _classify(exc: BaseException) -> str:
    return "codecommit_config" if isinstance(exc, CodeCommitConfigError) else "codecommit_error"


# ==========================================================================
# Public API (never raises)
# ==========================================================================
def push_to_codecommit(
    resource_type: str, flow_name: str, payload: Dict[str, Any], instance_id: str, env_name: str
) -> Dict[str, Any]:
    """Write one exported resource to ``{folder}/{name}.json`` in CodeCommit. Never raises.

    Returns one of:

    * ``{"success": True, "changed": True, "commit": <id>, "path": ...}``
    * ``{"success": True, "changed": False, "path": ...}`` - the file in the
      branch is byte-identical, so no empty commit is created;
    * ``{"success": False, "skipped": True, "reason": "push_disabled" | "not_configured"}``;
    * ``{"success": False, "error_type": "codecommit_config" | "codecommit_error", "error": ...}``.

    The caller logs the result and carries on - the S3 object is already written.
    """
    try:
        settings = _settings()
        if settings is None:
            return {"success": False, "skipped": True, "reason": _skip_reason()}
        folder = _FOLDERS.get(resource_type)
        if folder is None:
            raise ValueError(f"Unsupported resource_type for Git: {resource_type}")
        path = f"{folder}/{git_file_name(flow_name)}"
        document = _extract_flow_content(resource_type, payload)
        body = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        message = _export_commit_message(resource_type, flow_name, payload, env_name, instance_id)
        result = _put_file(settings[0], settings[1], path, body, message)
        result["path"] = path
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        error_type = _classify(exc)
        logger.error("CodeCommit push failed (%s): %s", error_type, exc, exc_info=True)
        return {"success": False, "error_type": error_type, "error": str(exc)}


def push_manifest_to_codecommit(
    exported_flows: List[Dict[str, Any]], env_name: str, instance_id: str, timestamp: str
) -> Dict[str, Any]:
    """Write ``manifest.json`` (merged per resource_type) to CodeCommit. Never raises.

    Each bulk run replaces only its own resource type's section, so a flow bulk
    export does not erase the modules section written by an earlier run. Entries
    are sorted by name so two bulk runs over an unchanged instance produce an
    identical manifest and therefore no commit. Same shape as the Bitbucket
    manifest: ``generated_at``, ``env``, ``instance_id``, ``counts``, ``resources``.
    """
    try:
        settings = _settings()
        if settings is None:
            return {"success": False, "skipped": True, "reason": _skip_reason()}
        repository, branch = settings
        by_type: Dict[str, List[Dict[str, Any]]] = {}
        for item in exported_flows:
            rtype = item.get("resource_type", "contact_flow")
            entry = dict(item)
            entry.setdefault("file", f"{_FOLDERS.get(rtype, rtype)}/{git_file_name(item.get('resource_name'))}")
            by_type.setdefault(rtype, []).append(entry)
        name, email = _author()
        message = f"manifest: {len(exported_flows)} resource(s) [{env_name}/{instance_id}] {timestamp}"

        def operation(client: Any, head: Optional[str]) -> Dict[str, Any]:
            existing: Dict[str, Any] = {}
            current = _read(client, repository, head, _MANIFEST_PATH)
            if current:
                try:
                    existing = json.loads(current.decode("utf-8"))
                except ValueError:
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
            body = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
            # An identical resource list with a new timestamp is not a change worth a commit.
            if current:
                try:
                    old = json.loads(current.decode("utf-8"))
                    if {k: v for k, v in old.items() if k != "generated_at"} == {
                        k: v for k, v in manifest.items() if k != "generated_at"
                    }:
                        return {"success": True, "changed": False}
                except ValueError:
                    pass
            kwargs: Dict[str, Any] = {
                "repositoryName": repository,
                "branchName": branch,
                "fileContent": body,
                "filePath": _MANIFEST_PATH,
                "commitMessage": message,
                "name": name,
                "email": email,
            }
            if head is not None:
                kwargs["parentCommitId"] = head
            return {"success": True, "changed": True, "commit": client.put_file(**kwargs).get("commitId")}

        result = _with_head(repository, branch, operation)
        result["path"] = _MANIFEST_PATH
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        error_type = _classify(exc)
        logger.error("CodeCommit manifest push failed (%s): %s", error_type, exc, exc_info=True)
        return {"success": False, "error_type": error_type, "error": str(exc)}


def delete_stale_from_codecommit(
    resource_type: str, kept_flow_names: List[str], env_name: str, instance_id: str, timestamp: str
) -> Dict[str, Any]:
    """Mirror deletions: remove files whose resource no longer exists. Never raises.

    Guards (same as the Bitbucket publisher): gated by ``MIRROR_DELETIONS``;
    refuses an empty kept list (an empty listing is far more likely an
    API/permission failure than an empty instance, and acting on it would wipe
    the folder); touches one folder only, and only ``<folder>/<file>.json`` files
    directly in it (``_is_mirror_deletable``). ``kept_flow_names`` must include
    resources whose export *failed* in the same bulk run - a failure is not
    evidence the resource was deleted.

    Returns the result plus ``deleted`` - the repo-relative paths removed.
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
        settings = _settings()
        if settings is None:
            return {"success": False, "skipped": True, "deleted": [], "reason": _skip_reason()}
        repository, branch = settings
        kept_files = {git_file_name(name) for name in kept_flow_names}
        removed: List[str] = []
        name, email = _author()
        message = f"mirror deletions({resource_type}) [{env_name}/{instance_id}] {timestamp}"

        def operation(client: Any, head: Optional[str]) -> Dict[str, Any]:
            removed.clear()
            if head is None:
                return {"success": True, "changed": False}
            try:
                listing = client.get_folder(repositoryName=repository, commitSpecifier=head, folderPath=folder)
            except Exception as exc:  # noqa: BLE001
                if _error_code(exc) == "FolderDoesNotExistException":
                    return {"success": True, "changed": False}
                raise
            existing = [
                f["relativePath"]
                for f in listing.get("files", [])
                if _is_mirror_deletable(f"{folder}/{f.get('relativePath', '')}")
                and f.get("absolutePath", f"{folder}/{f['relativePath']}") == f"{folder}/{f['relativePath']}"
            ]
            stale = sorted(f for f in existing if f not in kept_files)
            if not stale:
                return {"success": True, "changed": False}
            commit = head
            for start in range(0, len(stale), _DELETE_BATCH):
                batch = stale[start : start + _DELETE_BATCH]
                commit = client.create_commit(
                    repositoryName=repository,
                    branchName=branch,
                    parentCommitId=commit,
                    commitMessage=message,
                    authorName=name,
                    email=email,
                    deleteFiles=[{"filePath": f"{folder}/{f}"} for f in batch],
                )["commitId"]
            removed.extend(f"{folder}/{f}" for f in stale)
            return {"success": True, "changed": True, "commit": commit}

        result = _with_head(repository, branch, operation)
        result["deleted"] = list(removed)
        if removed:
            logger.info("Mirrored %s deletion(s) in %s: %s", len(removed), folder, removed)
        return result
    except Exception as exc:  # noqa: BLE001 - public API must never raise
        error_type = _classify(exc)
        logger.error("CodeCommit deletion mirroring failed (%s): %s", error_type, exc, exc_info=True)
        return {"success": False, "error_type": error_type, "error": str(exc), "deleted": []}
