# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Mapping Storage for Contact Flow Importer

``MappingStorageMixin`` reads and writes *override mappings* - resolution step
2. An override pins ``(token, key)`` to an explicit target value for the
cases a live name lookup cannot solve: a Lex alias whose IDs differ between
accounts, a renamed resource, a cross-account Lambda. Four stores are
supported, selected by ``MAPPING_STORAGE``:

* ``connect_data_table`` (default) - a Connect Data Table named
  ``CONNECT_DATA_TABLE_NAME`` with primary attributes ``token``/``key`` and a
  ``value`` attribute; editable by operators in the Connect console.
* ``parameter_store`` - ``/connect-flow-promotion/{env}/flow-mappings/{token}/{key}``
  (multi-segment keys such as ``lex_bot_alias`` ``BOT/ALIAS`` append
  ``/{segment2}``).
* ``dynamodb`` - table ``MAPPING_TABLE_NAME`` (default ``connect-flow-mappings``).
* ``s3`` - one JSON document at ``MAPPING_S3_BUCKET``/``MAPPING_S3_KEY``.

The S3 and DynamoDB defaults are **environment-derived** - they interpolate the
target environment, never a literal bucket copied from one environment.

Machine-written entries live in their own namespace, ``contact_flow_id``
(source flow UUID -> target flow ARN, written after every flow import), so
they can never shadow or be mistaken for an operator's ``contact_flow``
override; the resolver checks them against the target's live flows before use.
"""

import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

from botocore.exceptions import ClientError

from retry_utils import retry_operation
from utils.errors import MappingError

logger = logging.getLogger(__name__)

_STORES = ("connect_data_table", "parameter_store", "dynamodb", "s3")
_SSM_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-/]")
#: Tokens whose key is ``segment1/segment2`` (two IDs) rather than one name.
_MULTI_SEGMENT_TOKENS = ("lex_bot_alias", "bedrock_agent_alias")
#: Conditional-write attempts for the S3 mapping document, and the error codes
#: S3 returns when the precondition fails (412) or a concurrent write conflicts (409).
_S3_WRITE_ATTEMPTS = 5
_S3_CONDITION_FAILED = ("PreconditionFailed", "ConditionalRequestConflict")
#: Namespace of the importer's own source flow ID -> target flow ARN records.
MACHINE_FLOW_ID_TOKEN = "contact_flow_id"
#: Namespaces the importer writes itself; accepted by the loader although no placeholder uses them.
_MACHINE_TOKENS = (MACHINE_FLOW_ID_TOKEN,)


class MappingStorageMixin:
    """Override mappings ``{token: {key: value}}`` backed by one of four stores."""

    def _init_mapping_storage(self) -> None:
        """Read the store configuration from the environment (once per resolver).

        Unknown ``MAPPING_STORAGE`` values fall back to the default with a
        warning: a typo in Terraform must not silently disable overrides.
        """
        env = self.target_env
        store = os.environ.get("MAPPING_STORAGE", "connect_data_table").strip().lower() or "connect_data_table"
        if store not in _STORES:
            logger.warning("Unknown MAPPING_STORAGE %r; using connect_data_table", store)
            store = "connect_data_table"
        self.mapping_storage = store
        self.mapping_data_table_name = os.environ.get("CONNECT_DATA_TABLE_NAME", "").strip()
        self.mapping_table_name = os.environ.get("MAPPING_TABLE_NAME", "connect-flow-mappings").strip()
        # Required for the s3 store; no derived fallback name (bucket squatting).
        self.mapping_s3_bucket = os.environ.get("MAPPING_S3_BUCKET", "").strip()
        self.mapping_s3_key = os.environ.get("MAPPING_S3_KEY", f"connect-flow-promotion/flow-mappings/{env}.json").strip()
        self._overrides: Dict[str, Dict[str, str]] = {}
        self._overrides_loaded = False
        logger.debug("Mapping storage: %s (env %s)", store, env)

    def _ssm_parameter_path(self, token: str, key: str) -> str:
        """``/connect-flow-promotion/{env}/flow-mappings/{token}/{key}`` with SSM-safe characters.

        Multi-segment keys keep their second segment as a path component so
        an operator can list every alias of one bot with GetParametersByPath.

        Args:
            token: placeholder token (``queue``, ``lex_bot_alias``, ...).
            key: decoded key; ``/`` separates segments only for multi-segment tokens.

        Returns:
            The full parameter name.
        """
        parts = [p for p in str(key).split("/") if p] if token in _MULTI_SEGMENT_TOKENS else [str(key)]
        safe = [_SSM_UNSAFE.sub("_", p.replace("/", "_")) for p in parts]
        return "/".join([f"/connect-flow-promotion/{self.target_env}/flow-mappings", token, *safe])

    def _load_mappings(self) -> Dict[str, Dict[str, str]]:
        """Load overrides from the configured store, once; failures degrade to none.

        A store outage must not block imports that never needed an override,
        so errors are logged (with the store name) and an empty map is used.
        """
        if self._overrides_loaded:
            return self._overrides
        loader = {
            "connect_data_table": self._load_from_connect_data_table,
            "parameter_store": self._load_from_parameter_store,
            "dynamodb": self._load_from_dynamodb,
            "s3": self._load_from_s3,
        }[self.mapping_storage]
        try:
            loaded = loader() or {}
        except Exception as exc:  # noqa: BLE001 - overrides are optional
            logger.warning("Override mappings unavailable from %s: %s", self.mapping_storage, exc)
            loaded = {}
        known = set(self._known_tokens()) | set(_MACHINE_TOKENS) if hasattr(self, "_known_tokens") else set()
        unknown = sorted(t for t in loaded if known and t not in known)
        if unknown:
            # A typo'd token ("queues", "lambda_function") would silently never apply.
            logger.warning(
                "Override store %s has entries for unknown placeholder type(s) %s; ignored",
                self.mapping_storage,
                unknown,
            )
        self._overrides = {
            token: {str(k).strip(): str(v).strip() for k, v in values.items() if str(v).strip()}
            for token, values in loaded.items()
            if token not in unknown
        }
        self._overrides_loaded = True
        total = sum(len(v) for v in self._overrides.values())
        if total:
            logger.info("Loaded %s override mapping(s) from %s", total, self.mapping_storage)
        return self._overrides

    def get_override(self, token: str, key: str) -> Optional[str]:
        """Override value for ``(token, key)`` or None; key match is exact, then case-insensitive.

        Args:
            token: placeholder token.
            key: decoded key (source name or raw UUID).

        Returns:
            The stored value (stripped), or None.
        """
        values = self._load_mappings().get(token) or {}
        if key in values:
            return values[key]
        lowered = str(key).lower()
        for candidate, value in values.items():
            if candidate.lower() == lowered:
                return value
        return None

    def _write_mapping(self, token: str, key: str, value: str) -> bool:
        """Persist one mapping to the configured store and the in-memory cache. Never raises.

        Args:
            token: placeholder token.
            key: mapping key (for flows: the SOURCE flow ID).
            value: target value (ARN / UUID / name).

        Returns:
            True when the store accepted the write.
        """
        writer = {
            "connect_data_table": self._write_to_connect_data_table,
            "parameter_store": self._write_to_parameter_store,
            "dynamodb": self._write_to_dynamodb,
            "s3": self._write_to_s3,
        }[self.mapping_storage]
        try:
            writer(token, key, value)
        except Exception as exc:  # noqa: BLE001 - a failed write is reported, not fatal
            logger.warning("Could not write mapping %s/%s to %s: %s", token, key, self.mapping_storage, exc)
            return False
        self._overrides.setdefault(token, {})[key] = value
        return True

    # ------------------------------------------------------------------ connect data table
    def _load_from_connect_data_table(self) -> Dict[str, Dict[str, str]]:
        """Records of the mapping Data Table: primary ``token``/``key``, attribute ``value``.

        ListDataTableValues returns one entry per (record, attribute); entries
        for other attributes are ignored so operators can add a ``notes`` column.

        Returns:
            ``{token: {key: value}}``; empty when the table is not configured
            or does not exist in the target.
        """
        if not self.mapping_data_table_name:
            logger.info("CONNECT_DATA_TABLE_NAME not set; no Data Table overrides")
            return {}
        table = self._load_connect_data_tables().get(self.mapping_data_table_name)
        if table is None:
            logger.warning("Mapping Data Table %r not found in the target instance", self.mapping_data_table_name)
            return {}
        result: Dict[str, Dict[str, str]] = {}
        ignored = incomplete = 0
        for entry in self._retry_api_call(
            "list_data_table_values", "Values", InstanceId=self.connect.instance_id, DataTableId=table["id"]
        ):
            if (entry.get("AttributeName") or "").lower() != "value":
                ignored += 1
                continue
            primary = {p.get("AttributeName", "").lower(): p.get("Value") for p in entry.get("PrimaryValues") or []}
            token, key = primary.get("token"), primary.get("key")
            if token and key and entry.get("Value") not in (None, ""):
                if key in result.get(token, {}) and result[token][key] != entry["Value"]:
                    logger.warning("Mapping Data Table has conflicting values for %s/%s; last one wins", token, key)
                result.setdefault(token, {})[key] = entry["Value"]
            else:
                incomplete += 1
        if incomplete:
            logger.warning(
                "Mapping Data Table %r: %s record(s) without token/key/value skipped", table["id"], incomplete
            )
        logger.debug("Mapping Data Table: %s non-value attribute entr(y/ies) ignored", ignored)
        return result

    def _write_to_connect_data_table(self, token: str, key: str, value: str) -> None:
        """Create the record, or update it when it already exists."""
        table = self._load_connect_data_tables().get(self.mapping_data_table_name or "")
        if table is None:
            raise MappingError(f"mapping Data Table {self.mapping_data_table_name!r} not found")
        values = [
            {
                "PrimaryValues": [{"AttributeName": "token", "Value": token}, {"AttributeName": "key", "Value": key}],
                "AttributeName": "value",
                "Value": value,
            }
        ]
        response = self._retry_api_call(
            "batch_create_data_table_value", InstanceId=self.connect.instance_id, DataTableId=table["id"], Values=values
        )
        if (response or {}).get("Failed"):
            logger.debug("Mapping %s/%s exists in Data Table; updating", token, key)
            self._retry_api_call(
                "batch_update_data_table_value",
                InstanceId=self.connect.instance_id,
                DataTableId=table["id"],
                Values=values,
            )

    # ------------------------------------------------------------------ parameter store
    def _load_from_parameter_store(self) -> Dict[str, Dict[str, str]]:
        """Every parameter under ``/connect-flow-promotion/{env}/flow-mappings/`` (recursive).

        Returns:
            ``{token: {key: value}}``; for multi-segment tokens the key is
            ``segment1/segment2`` again.
        """
        import boto3

        ssm = boto3.client("ssm", region_name=self.region)
        root = f"/connect-flow-promotion/{self.target_env}/flow-mappings/"
        result: Dict[str, Dict[str, str]] = {}
        token_: Optional[str] = None
        while True:
            # GetParametersByPath returns at most 10 parameters per page.
            kwargs: Dict[str, Any] = {"Path": root, "Recursive": True, "WithDecryption": True, "MaxResults": 10}
            if token_:
                kwargs["NextToken"] = token_
            page = retry_operation(ssm.get_parameters_by_path, operation_name="get_parameters_by_path", **kwargs)
            for param in page.get("Parameters", []) or []:
                parts = param["Name"][len(root) :].split("/")
                if len(parts) >= 2:
                    result.setdefault(parts[0], {})["/".join(parts[1:])] = param.get("Value", "")
            token_ = page.get("NextToken")
            if not token_:
                return result

    def _write_to_parameter_store(self, token: str, key: str, value: str) -> None:
        """Overwrite one String parameter."""
        import boto3

        ssm = boto3.client("ssm", region_name=self.region)
        retry_operation(
            ssm.put_parameter,
            operation_name="put_parameter",
            Name=self._ssm_parameter_path(token, key),
            Value=value,
            Type="String",
            Overwrite=True,
        )

    # ------------------------------------------------------------------ dynamodb
    def _load_from_dynamodb(self) -> Dict[str, Dict[str, str]]:
        """Items ``{env, mapping_id="token/key", token, key, value}`` for the target env.

        Table schema: hash key ``env`` (target environment), range key
        ``mapping_id`` (``token/key``) - one Query per invocation.

        Returns:
            ``{token: {key: value}}`` for the target environment.

        Raises:
            MappingError: when the table does not exist (reported by ``_load_mappings``).
        """
        import boto3

        table = boto3.resource("dynamodb", region_name=self.region).Table(self.mapping_table_name)
        result: Dict[str, Dict[str, str]] = {}
        kwargs: Dict[str, Any] = {
            "KeyConditionExpression": "#e = :env",
            "ExpressionAttributeNames": {"#e": "env"},
            "ExpressionAttributeValues": {":env": self.target_env},
        }
        while True:
            try:
                page = retry_operation(table.query, operation_name="dynamodb_query", **kwargs)
            except ClientError as exc:
                if (exc.response.get("Error") or {}).get("Code") == "ResourceNotFoundException":
                    raise MappingError(
                        f"DynamoDB mapping table {self.mapping_table_name!r} does not exist "
                        "(MAPPING_TABLE_NAME, hash key 'env', range key 'mapping_id')"
                    ) from exc
                raise
            for item in page.get("Items", []) or []:
                if item.get("token") and item.get("key") is not None:
                    result.setdefault(item["token"], {})[str(item["key"])] = str(item.get("value", ""))
            if "LastEvaluatedKey" not in page:
                return result
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    def _write_to_dynamodb(self, token: str, key: str, value: str) -> None:
        """Upsert one item (``put_item`` is idempotent for the same key)."""
        import boto3

        table = boto3.resource("dynamodb", region_name=self.region).Table(self.mapping_table_name)
        retry_operation(
            table.put_item,
            operation_name="dynamodb_put_item",
            Item={"env": self.target_env, "mapping_id": f"{token}/{key}", "token": token, "key": key, "value": value},
        )

    # ------------------------------------------------------------------ s3
    def _load_from_s3(self) -> Dict[str, Dict[str, str]]:
        """One JSON document ``{token: {key: value}}``; a missing object means no overrides."""
        import boto3

        return self._read_s3_document(boto3.client("s3", region_name=self.region))[0]

    def _read_s3_document(self, s3: Any) -> Tuple[Dict[str, Dict[str, str]], Optional[str]]:
        """``(document, ETag)``; ``({}, None)`` when the object does not exist yet."""
        if not self.mapping_s3_bucket:
            raise MappingError("MAPPING_STORAGE=s3 needs MAPPING_S3_BUCKET (a bucket you own); it is not set")
        try:
            response = retry_operation(
                s3.get_object, operation_name="get_object", Bucket=self.mapping_s3_bucket, Key=self.mapping_s3_key
            )
        except ClientError as exc:
            if (exc.response.get("Error") or {}).get("Code") in ("NoSuchKey", "404", "NotFound"):
                return {}, None
            raise
        data = json.loads(response["Body"].read().decode("utf-8-sig") or "{}")
        if not isinstance(data, dict):
            raise MappingError(f"s3://{self.mapping_s3_bucket}/{self.mapping_s3_key} is not a JSON object")
        document = {
            str(t): {str(k): str(v) for k, v in (vals or {}).items()}
            for t, vals in data.items()
            if isinstance(vals, dict)
        }
        return document, response.get("ETag")

    def _write_to_s3(self, token: str, key: str, value: str) -> None:
        """Read-modify-write the mapping document with an S3 conditional write.

        The put carries ``If-Match: <ETag read>`` (or ``If-None-Match: *`` when
        the document does not exist yet), so S3 itself rejects the write when
        another importer changed the document in between. The merge is then
        redone on the new version, up to ``_S3_WRITE_ATTEMPTS`` times; no write
        is ever silently lost. Sorted keys keep diffs reviewable.
        """
        import boto3

        s3 = boto3.client("s3", region_name=self.region)
        for attempt in range(1, _S3_WRITE_ATTEMPTS + 1):
            current, etag = self._read_s3_document(s3)
            current.setdefault(token, {})[key] = value
            condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
            try:
                retry_operation(
                    s3.put_object,
                    operation_name="put_object",
                    Bucket=self.mapping_s3_bucket,
                    Key=self.mapping_s3_key,
                    Body=json.dumps(current, indent=2, sort_keys=True).encode("utf-8"),
                    ContentType="application/json",
                    ServerSideEncryption="AES256",
                    **condition,
                )
                return
            except ClientError as exc:
                if (exc.response.get("Error") or {}).get("Code") not in _S3_CONDITION_FAILED:
                    raise
                logger.info(
                    "Mapping document changed during write of %s/%s (attempt %d of %d); re-merging",
                    token,
                    key,
                    attempt,
                    _S3_WRITE_ATTEMPTS,
                )
        raise MappingError(
            f"s3://{self.mapping_s3_bucket}/{self.mapping_s3_key} kept changing during the write; "
            f"{token}/{key} was not stored after {_S3_WRITE_ATTEMPTS} attempts"
        )
