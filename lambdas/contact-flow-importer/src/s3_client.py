# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
S3 Client for Contact Flow Importer

Reads exported flow / module / view documents from the export bucket, finds
the newest export of a named resource, and archives processed objects.

The exporter writes one object per save:
``{prefix}/{folder}/{env}/{instance_id}/{Name}_{YYYYMMDDTHHMMSSZ}.json``, so the
same resource normally has many versions under a prefix. Importing all of them
would replay history in random order; every listing therefore collapses to
the newest version per resource (timestamp suffix first, ``LastModified`` as a
tie-breaker). Git-style keys (``contact-flows/Name.json``) have no timestamp
and are always "the" version.

Responsibilities:
  - get_flow                 : read and parse one export document
  - list_flows               : newest export key per resource under a prefix
  - find_latest_flow_export  : newest export key for one resource name
  - archive_object           : move a processed object under the archive root
  - put_json                 : write a diagnostic JSON document
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from botocore.exceptions import ClientError

from retry_utils import RetryConfig, retry_operation
from utils.errors import FlowNotFoundError, FlowValidationError

logger = logging.getLogger(__name__)

_TIMESTAMP_SUFFIX = re.compile(r"^(?P<name>.+)_(?P<ts>\d{8}T\d{6}Z)\.json$")
#: Connect's content limit is 256 KB; anything far above that is not an export.
_MAX_DOCUMENT_BYTES = 5 * 1024 * 1024
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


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

    @staticmethod
    def _split_export_key(key: str) -> Tuple[str, Optional[str], str]:
        """Return ``(folder_prefix, timestamp, resource_stem)`` for an export key.

        The stem is the resource name as the exporter wrote it (``/`` already
        replaced by ``-`` and spaces by ``_``); the timestamp is None for
        Git-style keys.
        """
        folder, _, filename = key.rpartition("/")
        match = _TIMESTAMP_SUFFIX.match(filename)
        if match:
            return folder, match.group("ts"), match.group("name")
        return folder, None, filename[:-5] if filename.endswith(".json") else filename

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

    def list_flows(self, bucket: str, prefix: str, max_keys: int = 1000) -> List[str]:
        """Return the newest export key per resource under ``prefix`` (sorted).

        ``max_keys`` caps the number of *objects scanned*, not results, so a
        runaway prefix (e.g. the bucket root of a long-lived environment)
        cannot exhaust the Lambda timeout during listing. Non-JSON objects and
        anything under the archive root are skipped.

        Args:
            bucket: export bucket.
            prefix: key prefix (``connect-exports/contact-flows/dev01/``).
            max_keys: maximum number of objects to scan.

        Returns:
            Sorted keys, one per resource.
        """
        best: Dict[Tuple[str, str], Tuple[str, datetime, str]] = {}
        scanned = superseded = 0
        token: Optional[str] = None
        archive_prefix = f"{self.archive_root}/" if self.archive_root else None
        while True:
            kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix or "", "MaxKeys": min(1000, max_keys)}
            if token:
                kwargs["ContinuationToken"] = token
            page = retry_operation(
                self.client.list_objects_v2, config=self._retry, operation_name="list_objects_v2", **kwargs
            )
            for obj in page.get("Contents", []) or []:
                scanned += 1
                key = obj["Key"]
                if not key.endswith(".json") or (archive_prefix and key.startswith(archive_prefix)):
                    continue
                if key.rsplit("/", 1)[-1] == "manifest.json":
                    continue
                folder, ts, stem = self._split_export_key(key)
                rank = (ts or "", obj.get("LastModified") or _EPOCH)
                current = best.get((folder, stem))
                if current is None or rank > (current[0], current[1]):
                    superseded += 1 if current is not None else 0
                    best[(folder, stem)] = (rank[0], rank[1], key)
                else:
                    superseded += 1
            if not page.get("IsTruncated") or scanned >= max_keys:
                break
            token = page.get("NextContinuationToken")
        if scanned >= max_keys and page.get("IsTruncated"):
            logger.warning("list_flows(%s): stopped after scanning %s objects (max_keys)", prefix, scanned)
        if superseded:
            logger.info("Ignored %s superseded export version(s) under %s", superseded, prefix)
        keys = sorted(item[2] for item in best.values())
        logger.info("list_flows(s3://%s/%s): %s resource(s)", bucket, prefix, len(keys))
        return keys

    def find_latest_flow_export(self, bucket: str, prefix: str, flow_name: str, max_keys: int = 1000) -> Optional[str]:
        """Return the newest key whose resource stem matches ``flow_name``, or None.

        The name is normalised the way the exporter normalises file names
        (``/`` -> ``-``, space -> ``_``) and compared case-insensitively, so a
        caller can pass the display name from the console.

        Args:
            bucket: export bucket.
            prefix: key prefix to search.
            flow_name: resource (display) name.
            max_keys: maximum number of objects to scan.

        Returns:
            The newest matching key, or None.
        """
        wanted = (flow_name or "").strip().replace("/", "-").replace(" ", "_").lower()
        if not wanted:
            return None
        best: Optional[Tuple[str, datetime, str]] = None
        token: Optional[str] = None
        scanned = 0
        while True:
            kwargs: Dict[str, Any] = {"Bucket": bucket, "Prefix": prefix or "", "MaxKeys": min(1000, max_keys)}
            if token:
                kwargs["ContinuationToken"] = token
            page = retry_operation(
                self.client.list_objects_v2, config=self._retry, operation_name="list_objects_v2", **kwargs
            )
            for obj in page.get("Contents", []) or []:
                scanned += 1
                key = obj["Key"]
                if not key.endswith(".json") or key.startswith(f"{self.archive_root}/"):
                    continue
                _, ts, stem = self._split_export_key(key)
                if stem.lower() != wanted:
                    continue
                rank = (ts or "", obj.get("LastModified") or _EPOCH, key)
                if best is None or rank > best:
                    best = rank
            if not page.get("IsTruncated") or scanned >= max_keys:
                break
            token = page.get("NextContinuationToken")
        if best is None:
            logger.warning("No export found for %r under s3://%s/%s", flow_name, bucket, prefix)
            return None
        logger.info("Latest export for %s: %s", flow_name, best[2])
        return best[2]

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
            status: sub-folder (``imported``).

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
