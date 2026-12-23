# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
S3 Client for Contact Flow Importer

Reads exported flow / module / view documents from the export bucket, finds
the newest export of a named resource, and archives processed objects.

The exporter writes one object per save:
``{prefix}/{folder}/{env}/{instance_id}/{Stem}_{YYYYMMDDTHHMMSSZ}.json``, so the
same resource normally has many versions under a prefix. Importing all of them
would replay history in random order; every listing therefore collapses to
the newest version per resource (timestamp suffix first, ``LastModified`` as a
tie-breaker). Git-style keys (``contact-flows/Name.json``) have no timestamp
and are always "the" version.

Versions of one resource are the keys in the same folder whose stems compare
equal under ``connect_template.name_match_key`` - the exporter's S3 stem
replaces unsafe characters, so a display name, a Git stem and an S3 stem only
meet under that key.

Listings page through the whole prefix: stopping early hides resources (and
newer versions) that sort after the first page. ``LIST_MAX_OBJECTS`` (default
100000) caps the number of objects scanned so a runaway prefix cannot use up
the Lambda timeout; hitting it is logged at ERROR and recorded in
``listing_truncated``.

Responsibilities:
  - get_flow                 : read and parse one export document
  - list_flows               : newest export key per resource under a prefix
  - find_latest_flow_export  : newest export key for one resource name
  - newer_version            : a later save of the same resource, if any
  - archive_imported         : move imported keys and every OLDER version of them
  - archive_object           : move one object under the archive root
  - put_json                 : write a diagnostic JSON document
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from botocore.exceptions import ClientError

from connect_template import name_match_key
from retry_utils import RetryConfig, retry_operation
from utils.errors import FlowNotFoundError, FlowValidationError

logger = logging.getLogger(__name__)

_TIMESTAMP_SUFFIX = re.compile(r"^(?P<name>.+)_(?P<ts>\d{8}T\d{6}Z)\.json$")
#: Connect's content limit is 256 KB; anything far above that is not an export.
_MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
_DEFAULT_LIST_MAX_OBJECTS = 100_000
_PAGE_SIZE = 1000

#: (timestamp suffix, LastModified) - the order of saves of one resource.
Rank = Tuple[str, datetime]


class S3Client:
    """Retrying S3 helper bound to a region."""

    def __init__(self, client: Any = None, region: Optional[str] = None, archive_root: Optional[str] = None) -> None:
        """Create (or wrap) the boto3 S3 client.

        ``archive_root`` is excluded from every listing so archived objects
        are never re-imported by a batch run over the bucket root.
        """
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        if client is None:
            import boto3

            client = boto3.client("s3", region_name=self.region)
        self.client = client
        self.archive_root = (archive_root or os.environ.get("ARCHIVE_ROOT", "archive")).strip("/")
        self._retry = RetryConfig(max_attempts=3)
        #: True when the most recent listing stopped at ``LIST_MAX_OBJECTS``; read it right after the call.
        self.listing_truncated = False

    @staticmethod
    def _split_export_key(key: str) -> Tuple[str, Optional[str], str]:
        """Return ``(folder_prefix, timestamp, resource_stem)`` for an export key.

        The stem is the resource name as the exporter wrote it (``/`` already
        replaced by ``-``, spaces and unsafe characters by ``_``); the
        timestamp is None for Git-style keys.
        """
        folder, _, filename = key.rpartition("/")
        match = _TIMESTAMP_SUFFIX.match(filename)
        if match:
            return folder, match.group("ts"), match.group("name")
        return folder, None, filename[:-5] if filename.endswith(".json") else filename

    def _is_export_key(self, key: str) -> bool:
        """JSON objects outside the archive root, manifests excluded."""
        if not key.endswith(".json") or key.rsplit("/", 1)[-1] == "manifest.json":
            return False
        return not (self.archive_root and key.startswith(f"{self.archive_root}/"))

    @staticmethod
    def _list_cap(max_keys: Optional[int]) -> int:
        """Objects one listing may scan: ``max_keys`` when given, else ``LIST_MAX_OBJECTS`` (default 100000)."""
        if max_keys:
            return max(1, int(max_keys))
        raw = os.environ.get("LIST_MAX_OBJECTS", "").strip()
        if not raw:
            return _DEFAULT_LIST_MAX_OBJECTS
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value < 1:
            logger.warning("LIST_MAX_OBJECTS=%r is not a positive integer; using %s", raw, _DEFAULT_LIST_MAX_OBJECTS)
            return _DEFAULT_LIST_MAX_OBJECTS
        return value

    def _scan(self, bucket: str, prefix: str, max_keys: Optional[int] = None) -> Iterator[Dict[str, Any]]:
        """Yield every object under ``prefix`` across all pages, up to the scan cap.

        Sets ``listing_truncated`` (False at the start, True when the cap
        stopped the scan before the last page).
        """
        cap = self._list_cap(max_keys)
        self.listing_truncated = False
        scanned = 0
        token: Optional[str] = None
        while True:
            kwargs: Dict[str, Any] = {
                "Bucket": bucket,
                "Prefix": prefix or "",
                "MaxKeys": min(_PAGE_SIZE, cap - scanned),
            }
            if token:
                kwargs["ContinuationToken"] = token
            page = retry_operation(
                self.client.list_objects_v2, config=self._retry, operation_name="list_objects_v2", **kwargs
            )
            for obj in page.get("Contents", []) or []:
                scanned += 1
                yield obj
            if not page.get("IsTruncated"):
                return
            if scanned >= cap:
                self.listing_truncated = True
                logger.error(
                    "Listing s3://%s/%s stopped after %s objects (LIST_MAX_OBJECTS); resources or newer versions "
                    "after that point are not seen. Archive old exports or narrow the prefix.",
                    bucket,
                    prefix,
                    scanned,
                )
                return
            token = page.get("NextContinuationToken")
            if not token:
                logger.warning(
                    "list_objects_v2 s3://%s/%s: truncated page without a continuation token", bucket, prefix
                )
                return

    def _rank(self, key: str, obj: Dict[str, Any]) -> Rank:
        """Position of one save in the history of its resource (newer is greater)."""
        return (self._split_export_key(key)[1] or "", obj.get("LastModified") or _EPOCH)

    def get_flow(self, bucket: str, key: str) -> Dict[str, Any]:
        """Read and parse one export document.

        Raises ``FlowNotFoundError`` for a missing object (S3 events can
        arrive after a concurrent run archived the key) and
        ``FlowValidationError`` for anything that is not a JSON object, so the
        caller can tell "gone" from "broken". A UTF-8 BOM is tolerated -
        Windows editors add one when an operator hand-edits an export.

        Args:
            bucket: export bucket.
            key: object key (already URL-decoded).

        Returns:
            The parsed document (dict).
        """
        try:
            response = retry_operation(
                self.client.get_object, config=self._retry, operation_name="get_object", Bucket=bucket, Key=key
            )
        except ClientError as exc:
            code = str((exc.response.get("Error") or {}).get("Code", ""))
            if code in ("NoSuchKey", "404", "NotFound"):
                raise FlowNotFoundError(f"s3://{bucket}/{key} does not exist") from exc
            raise
        size = int(response.get("ContentLength") or 0)
        if size > _MAX_DOCUMENT_BYTES:
            raise FlowValidationError(f"s3://{bucket}/{key} is {size} bytes - not a Connect export")
        # Never trust ContentLength alone (it can be absent): read at most one
        # byte past the limit so an oversized body cannot exhaust memory.
        raw = response["Body"].read(_MAX_DOCUMENT_BYTES + 1)
        if len(raw) > _MAX_DOCUMENT_BYTES:
            raise FlowValidationError(
                f"s3://{bucket}/{key} is larger than {_MAX_DOCUMENT_BYTES} bytes - not a Connect export"
            )
        size = len(raw)
        text = raw.decode("utf-8-sig")
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise FlowValidationError(f"s3://{bucket}/{key} is not valid JSON: {exc}") from exc
        if not isinstance(document, dict):
            raise FlowValidationError(f"s3://{bucket}/{key} is not a JSON object")
        logger.debug("Read s3://%s/%s (%s bytes)", bucket, key, size)
        return document

    def list_flows(self, bucket: str, prefix: str, max_keys: Optional[int] = None) -> List[str]:
        """Return the newest export key per resource under ``prefix`` (sorted).

        Pages through the whole prefix; ``max_keys`` (default
        ``LIST_MAX_OBJECTS``) caps the number of *objects scanned*, not
        results. Non-JSON objects, manifests and anything under the archive
        root are skipped. ``listing_truncated`` tells whether the cap was hit.

        Args:
            bucket: export bucket.
            prefix: key prefix (``connect-exports/contact-flows/dev01/``).
            max_keys: maximum number of objects to scan.

        Returns:
            Sorted keys, one per resource.
        """
        best: Dict[Tuple[str, str], Tuple[Rank, str]] = {}
        superseded = 0
        for obj in self._scan(bucket, prefix, max_keys):
            key = obj["Key"]
            if not self._is_export_key(key):
                continue
            folder, _, stem = self._split_export_key(key)
            resource = (folder, name_match_key(stem))
            candidate = (self._rank(key, obj), key)
            current = best.get(resource)
            if current is not None:
                superseded += 1
            if current is None or candidate > current:
                best[resource] = candidate
        if superseded:
            logger.info("Ignored %s superseded export version(s) under %s", superseded, prefix)
        keys = sorted(item[1] for item in best.values())
        logger.info("list_flows(s3://%s/%s): %s resource(s)", bucket, prefix, len(keys))
        return keys

    def find_latest_flow_export(
        self, bucket: str, prefix: str, flow_name: str, max_keys: Optional[int] = None
    ) -> Optional[str]:
        """Return the newest key whose resource stem matches ``flow_name``, or None.

        Name and stem are both reduced with ``connect_template.name_match_key``
        (the exporter's S3 stem rules, case-insensitive), so a caller can pass
        the display name from the console - including names with characters
        the exporter replaces, such as ``Main IVR (v2)``.

        Args:
            bucket: export bucket.
            prefix: key prefix to search.
            flow_name: resource (display) name.
            max_keys: maximum number of objects to scan (default ``LIST_MAX_OBJECTS``).

        Returns:
            The newest matching key, or None.
        """
        wanted = name_match_key(flow_name)
        if not wanted:
            return None
        best: Optional[Tuple[Rank, str]] = None
        for obj in self._scan(bucket, prefix, max_keys):
            key = obj["Key"]
            if not self._is_export_key(key) or name_match_key(self._split_export_key(key)[2]) != wanted:
                continue
            candidate = (self._rank(key, obj), key)
            if best is None or candidate > best:
                best = candidate
        if best is None:
            logger.warning("No export found for %r under s3://%s/%s", flow_name, bucket, prefix)
            return None
        logger.info("Latest export for %s: %s", flow_name, best[1])
        return best[1]

    def newer_version(self, bucket: str, key: str) -> Optional[str]:
        """Return the newest save of ``key``'s resource that is newer than ``key``, or None.

        S3 event notifications are not ordered: the event of an older save
        can arrive after a newer one was imported, and importing it would
        roll the target back. Only keys starting with ``key``'s own stem are
        listed (one short listing per event); the exporter always writes the
        same stem for the same resource.
        """
        folder, _, stem = self._split_export_key(key)
        wanted = name_match_key(stem)
        own: Optional[Rank] = None
        newest: Optional[Tuple[Rank, str]] = None
        for obj in self._scan(bucket, f"{folder}/{stem}" if folder else stem):
            candidate_key = obj["Key"]
            candidate_folder, _, candidate_stem = self._split_export_key(candidate_key)
            if candidate_folder != folder or not self._is_export_key(candidate_key):
                continue
            if name_match_key(candidate_stem) != wanted:
                continue
            rank = self._rank(candidate_key, obj)
            if candidate_key == key:
                own = rank
            elif newest is None or (rank, candidate_key) > newest:
                newest = (rank, candidate_key)
        if newest is None:
            return None
        if own is None:
            own = (self._split_export_key(key)[1] or "", _EPOCH)
        return newest[1] if newest[0] > own else None

    def archive_imported(self, bucket: str, keys: List[str], archive_root: Optional[str] = None) -> Dict[str, int]:
        """Archive imported ``keys`` and every OLDER version of the same resources.

        Moving only the imported key would leave the previous saves under the
        prefix, and the next run would pick the newest of those and re-apply
        older content. Each folder is listed once; for every imported key the
        strictly older versions (same folder, same ``name_match_key`` stem,
        older timestamp / LastModified) go to ``{root}/superseded/...`` first,
        then the key itself to ``{root}/imported/...``. Newer versions are
        never touched. When an older version cannot be moved, the imported
        key is left in place too: the next run then re-imports the newest
        content (unchanged) instead of falling back to an older save. Never
        raises.

        Args:
            bucket: bucket holding ``keys`` (the archive lives in the same bucket).
            keys: imported keys.
            archive_root: archive prefix (``ARCHIVE_ROOT``).

        Returns:
            ``{"archived": imported keys moved, "superseded": older versions moved, "kept": imported keys left}``.
        """
        root = (archive_root or self.archive_root or "archive").strip("/")
        outcome = {"archived": 0, "superseded": 0, "kept": 0}
        by_folder: Dict[str, List[str]] = {}
        for key in sorted(set(keys)):
            by_folder.setdefault(self._split_export_key(key)[0], []).append(key)
        for folder, imported in sorted(by_folder.items()):
            try:
                versions = self._folder_versions(bucket, folder)
            except Exception as exc:  # noqa: BLE001 - archiving is housekeeping
                logger.warning("Could not list s3://%s/%s/ to archive imported keys: %s", bucket, folder, exc)
                outcome["kept"] += len(imported)
                continue
            for key in imported:
                siblings = versions.get(name_match_key(self._split_export_key(key)[2]), [])
                own = next((rank for rank, sibling in siblings if sibling == key), None)
                if own is None:
                    logger.warning(
                        "s3://%s/%s is not in the folder listing any more; nothing archived for it", bucket, key
                    )
                    outcome["kept"] += 1
                    continue
                older = sorted(sibling for rank, sibling in siblings if rank < own)
                moved = sum(1 for sibling in older if self.archive_object(bucket, sibling, root, status="superseded"))
                outcome["superseded"] += moved
                if moved < len(older):
                    logger.error(
                        "%s of %s older version(s) of s3://%s/%s could not be archived; the imported key is left in "
                        "place so the next run re-imports it instead of an older save",
                        len(older) - moved,
                        len(older),
                        bucket,
                        key,
                    )
                    outcome["kept"] += 1
                elif self.archive_object(bucket, key, root):
                    outcome["archived"] += 1
                else:
                    outcome["kept"] += 1
        if outcome["superseded"]:
            logger.info("Archived %s superseded version(s) of imported resources", outcome["superseded"])
        return outcome

    def _folder_versions(self, bucket: str, folder: str) -> Dict[str, List[Tuple[Rank, str]]]:
        """``{name_match_key(stem): [(rank, key)]}`` for the export keys directly in ``folder``."""
        versions: Dict[str, List[Tuple[Rank, str]]] = {}
        for obj in self._scan(bucket, f"{folder}/" if folder else ""):
            key = obj["Key"]
            key_folder, _, stem = self._split_export_key(key)
            if key_folder == folder and self._is_export_key(key):
                versions.setdefault(name_match_key(stem), []).append((self._rank(key, obj), key))
        return versions

    def archive_object(
        self, bucket: str, key: str, archive_root: Optional[str] = None, status: str = "imported"
    ) -> Optional[str]:
        """Move ``key`` to ``{archive_root}/{status}/{YYYY/MM/DD}/{key}``; return the new key.

        Archiving makes the S3 trigger idempotent: a processed object is no
        longer under the import prefix, so a replayed batch will not re-import
        it. Copy-then-delete is used because S3 has no rename. Never raises -
        a failed archive is logged and the import result stands.

        Args:
            bucket: bucket holding ``key`` (the archive lives in the same bucket).
            key: object to move.
            archive_root: archive prefix (``ARCHIVE_ROOT``).
            status: sub-folder (``imported``, or ``superseded`` for older versions).

        Returns:
            The archive key, or None when archiving failed.
        """
        root = (archive_root or self.archive_root or "archive").strip("/")
        if key.startswith(f"{root}/"):
            return key
        target = f"{root}/{status}/{datetime.now(timezone.utc).strftime('%Y/%m/%d')}/{key}"
        try:
            retry_operation(
                self.client.copy_object,
                config=self._retry,
                operation_name="copy_object",
                Bucket=bucket,
                Key=target,
                CopySource={"Bucket": bucket, "Key": key},
                MetadataDirective="COPY",
                ServerSideEncryption="AES256",
            )
        except Exception as exc:  # noqa: BLE001 - archiving is housekeeping
            logger.warning("Could not archive s3://%s/%s (copy failed): %s", bucket, key, exc)
            return None
        try:
            retry_operation(
                self.client.delete_object, config=self._retry, operation_name="delete_object", Bucket=bucket, Key=key
            )
        except Exception as exc:  # noqa: BLE001 - archiving is housekeeping
            # Copy done, source still there: the next batch run imports it again.
            # That re-applies the same template (an update with unchanged content),
            # so nothing breaks, but it is reported loudly so the leftover is removed.
            logger.error(
                "Copied s3://%s/%s to %s but could not delete the source (%s); it stays under the import prefix "
                "and will be imported again by the next batch run. Delete it by hand.",
                bucket,
                key,
                target,
                exc,
            )
            return None
        logger.info("Archived s3://%s/%s -> %s", bucket, key, target)
        return target

    def put_json(self, bucket: str, key: str, data: Any) -> Optional[str]:
        """Write ``data`` as pretty JSON (SSE-S3); return the key or None. Never raises.

        Used for diagnostics only (rejected module content), so a write
        failure must not mask the original import error.
        """
        try:
            retry_operation(
                self.client.put_object,
                config=self._retry,
                operation_name="put_object",
                Bucket=bucket,
                Key=key,
                Body=json.dumps(data, indent=2, ensure_ascii=False, default=str).encode("utf-8"),
                ContentType="application/json",
                ServerSideEncryption="AES256",
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics are best-effort
            logger.warning("Could not write s3://%s/%s: %s", bucket, key, exc)
            return None
        return key
