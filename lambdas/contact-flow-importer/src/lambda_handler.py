# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Lambda Handler for Contact Flow Importer

Entry point: proxy setup (BEFORE any boto3 import), client singletons and
trigger routing. All real work is delegated.

Trigger sources:
  - S3 ObjectCreated                (``Records[0].s3``)            -> import that object
  - EventBridge schedule            (``action == "batch_import"``) -> import all under a prefix
  - API Gateway / manual invocation (``flow_names`` / ``keys``)    -> plan or import named resources

Delegates to:
  - event_handlers   : _handle_s3_event / _handle_batch_import / _handle_api_import
                       (validation, plan, preflight, multi-pass, rollback, release, archive, metrics)
  - flow_importer    : two-phase stub + upsert import (globals wired by _initialize_clients)
  - mapping_resolver : placeholder resolution (MappingResolver + six mixins)
  - connect_client   : ConnectClient (retrying, type-scoped lookups)
  - s3_client        : S3Client (read / list / find latest / archive)
  - sns_notifier, git_publisher : notifications, optional Git audit trail

Environment variables:
  TARGET_INSTANCE_ID (required)    target Connect instance
  TARGET_ENV (required)            target environment name
  SOURCE_ENV                       source environment name (default dev01)
  S3_BUCKET                        export bucket (required for batch/API imports; no default). A request
                                   ``bucket`` must equal it; S3 events for other buckets are ignored when set
  PLAN_PREFIX                      prefix of plan deliveries, readable by requests (default plans)
  LIST_MAX_OBJECTS                 objects one S3 listing may scan (default 100000)
  MAPPING_STORAGE                  connect_data_table (default) | parameter_store | dynamodb | s3
  CONNECT_DATA_TABLE_NAME          mapping Data Table (MAPPING_STORAGE=connect_data_table)
  MAPPING_TABLE_NAME               DynamoDB store (default connect-flow-mappings)
  MAPPING_S3_BUCKET                S3 store bucket (required when MAPPING_STORAGE=s3; no default)
  MAPPING_S3_KEY                   S3 store key (default connect-flow-promotion/flow-mappings/{TARGET_ENV}.json)
  ARCHIVE_AFTER_IMPORT             move imported S3 objects and their older versions (default false)
  ARCHIVE_ROOT                     archive prefix (default archive)
  IMPORT_UNPUBLISHED               import templates whose source status is SAVED (default false)
  PREFLIGHT                        plan API imports before writing anything (default true)
  ROLLBACK_ON_FAILURE              default of the request's rollback_on_failure (default true)
  CREATE_VERSION_BEFORE_UPDATE     version a resource before overwriting it (default true)
  RELEASE_ALIAS_NAME               alias moved to new versions after a successful apply (empty = off)
  ALLOWED_OVERRIDE_ACCOUNTS        extra accounts mapping overrides may point at (comma separated)
  METRICS_NAMESPACE                CloudWatch EMF namespace (default ConnectFlowPromotion)
  FORCE_IMPORT_WITH_DUMMIES        import even with dummy references (default false)
  STRICT_NO_RANDOM_SUBSTITUTION    deterministic dummy UUIDs only (default true)
  STRIP_DATA_TABLE_BLOCKS          drop Data Table blocks the target cannot satisfy (default false)
  STRIP_MODULE_INVALID_BLOCKS      drop blocks Connect rejects in module content (default false)
  DUMP_INVALID_MODULE_CONTENT      write rejected module JSON to S3 (default false)
  DUMP_INVALID_MODULE_TO_LOGS      write rejected module JSON to CloudWatch (default false)
  BITBUCKET_PUSH_ENABLED           push imported artifacts back to Git (default false)
  SNS_NOTIFICATION_TOPIC_ARN       notifications (unset = SNS disabled)
  AWS_REGION                       region (default us-east-1)
  HTTPS_PROXY / HTTP_PROXY / NO_PROXY   corporate proxy (NO_PROXY is EXTENDED)
  LOG_LEVEL                        log level (default INFO)
  LOG_FORMAT                       json (default) -> JsonFormatter, anything else -> plain
"""

import logging
import os
from typing import Any, Dict, List, Optional

# Placeholder corporate domains that bypass the proxy: replace with your own.
_CORPORATE_DOMAINS = (".corp.example.com", ".srv.corp.example.com")
_VPC_ENDPOINT_SERVICES = ("s3", "ssm", "dynamodb", "secretsmanager")
_ALWAYS_BYPASS = ("169.254.169.254", "169.254.170.2", "localhost", "127.0.0.1")


def _setup_proxy_environment() -> None:
    """Fill proxy vars if unset and EXTEND (never overwrite) ``NO_PROXY``.

    1. Read the current ``NO_PROXY``.
    2. If it already contains the S3 endpoints, leave it as-is and log that
       VPC endpoints are in use.
    3. Otherwise append the required endpoints, preserving caller entries.

    The importer may be invoked with a deliberately tuned ``NO_PROXY`` from
    the deployment layer, so discarding it would break those routes.
    Endpoints missing from ``NO_PROXY`` traverse the proxy, which nulls
    ``aws:sourceVpce`` and resource policies then deny the call. (The
    exporter overwrites instead - a different deployment contract.)
    """
    log = logging.getLogger(__name__)
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    if (https_proxy or http_proxy) and not os.environ.get("HTTPS_PROXY"):
        os.environ["HTTPS_PROXY"] = https_proxy or http_proxy  # type: ignore[assignment]
    if (https_proxy or http_proxy) and not os.environ.get("HTTP_PROXY"):
        os.environ["HTTP_PROXY"] = http_proxy or https_proxy  # type: ignore[assignment]

    region = os.environ.get("AWS_REGION", "us-east-1")
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    entries = [e.strip() for e in current.split(",") if e.strip()]
    if f"s3.{region}.amazonaws.com" in entries or f".s3.{region}.amazonaws.com" in entries:
        log.info("NO_PROXY already contains the S3 endpoints - VPC endpoints in use; leaving it as-is")
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = current
        return
    required: List[str] = list(_ALWAYS_BYPASS) + list(_CORPORATE_DOMAINS)
    for service in _VPC_ENDPOINT_SERVICES:
        required += [f".{service}.{region}.amazonaws.com", f"{service}.{region}.amazonaws.com"]
    for entry in required:
        if entry not in entries:
            entries.append(entry)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(entries)


_setup_proxy_environment()

import flow_importer  # noqa: E402  (imports botocore)
from connect_client import ConnectClient  # noqa: E402
from event_handlers import (  # noqa: E402
    _handle_api_import,
    _handle_batch_import,
    _handle_s3_event,
    _response,
    _set_deadline,
)
from mapping_resolver import MappingResolver  # noqa: E402
from s3_client import S3Client  # noqa: E402
from utils.logger import setup_logger  # noqa: E402

logger = setup_logger(__name__)

_REQUIRED_ENV = ("TARGET_INSTANCE_ID", "TARGET_ENV")
#: boto3 clients are reused across warm invocations (TLS set-up is the cold-start cost);
#: the ConnectClient / MappingResolver wrappers are rebuilt per invocation so name
#: caches never leak resources deleted between runs.
_BOTO_CONNECT: Optional[Any] = None
_S3_WRAPPER: Optional[S3Client] = None


def _initialize_clients() -> None:
    """Build the per-invocation clients and wire them into ``flow_importer``'s globals.

    A fresh ``MappingResolver`` per invocation: the target instance's
    resources change between runs and a stale Name -> ARN map would resolve
    to deleted resources.
    """
    global _BOTO_CONNECT, _S3_WRAPPER
    instance_id = os.environ["TARGET_INSTANCE_ID"].strip()
    region = os.environ.get("AWS_REGION", "us-east-1")
    connect = ConnectClient(instance_id, region=region, client=_BOTO_CONNECT)
    _BOTO_CONNECT = connect.client
    if _S3_WRAPPER is None:
        _S3_WRAPPER = S3Client(region=region)
    resolver = MappingResolver(
        connect,
        target_env=os.environ.get("TARGET_ENV", "").strip(),
        source_env=os.environ.get("SOURCE_ENV", "dev01").strip(),
        region=region,
        s3_client=_S3_WRAPPER,
    )
    flow_importer._set_clients(connect, _S3_WRAPPER, resolver)
    logger.debug("Clients initialised for instance %s (%s)", instance_id, region)


def _detect_trigger(event: Any) -> str:
    """Return ``s3`` | ``batch`` | ``api``; anything unrecognised is treated as manual."""
    if isinstance(event, dict):
        records = event.get("Records")
        if isinstance(records, list) and records and isinstance(records[0], dict) and "s3" in records[0]:
            return "s3"
        if event.get("action") == "batch_import":
            return "batch"
    return "api"


def handler(event: Dict[str, Any], context: Any = None) -> Dict[str, Any]:
    """Lambda entry point: validate env, wire clients, route by trigger.

    Unexpected exceptions are notified via SNS and re-raised so the
    invocation fails visibly (async retries / DLQ); per-resource failures
    never reach here - they are part of the normal response body.
    """
    missing = [name for name in _REQUIRED_ENV if not os.environ.get(name, "").strip()]
    if missing:
        logger.error("Missing required environment variables: %s", missing)
        return _response(500, {"error": f"Missing required environment variables: {missing}", "missing": missing})
    trigger = _detect_trigger(event)
    request_id = getattr(context, "aws_request_id", None)
    logger.info("Import trigger: %s", trigger, extra={"aws_request_id": request_id})
    try:
        _set_deadline(context)
        _initialize_clients()
        if trigger == "s3":
            return _handle_s3_event(event)
        if trigger == "batch":
            return _handle_batch_import(event)
        return _handle_api_import(event if isinstance(event, dict) else {})
    except Exception as exc:
        logger.exception("Import invocation failed (%s)", trigger)
        from sns_notifier import _notify_batch_results

        _notify_batch_results(
            {"failed": 1, "imported": 0, "error": f"{type(exc).__name__}: {exc} (request {request_id})"}, trigger
        )
        raise
