# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
utils/logger.py — Structured (JSON) logging for CloudWatch Logs Insights

One JSON object per line lets operators query by ``resource_name`` or
``import_status`` across thousands of imports instead of grepping free text.
``LOG_FORMAT=json`` (default) selects ``JsonFormatter``; any other value keeps
a plain-text format for local runs.

Responsibilities:
  - JsonFormatter  : single-line JSON records incl. ``extra=`` fields
  - setup_logger   : configure the root logger once (no duplicate handlers)
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional

#: LogRecord attributes that are never copied into the JSON payload.
_RESERVED = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName", "levelname",
    "levelno", "lineno", "module", "msecs", "message", "msg", "name", "pathname", "process",
    "processName", "relativeCreated", "stack_info", "thread", "threadName", "taskName",
}  # fmt: skip
_PLAIN_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class JsonFormatter(logging.Formatter):
    """Render records as single-line JSON, including ``extra=`` fields."""

    def format(self, record: logging.LogRecord) -> str:
        """Serialise one record; values that are not JSON-native fall back to ``str``."""
        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        aws_request_id = getattr(record, "aws_request_id", None)
        if aws_request_id:
            payload["aws_request_id"] = aws_request_id
        for key, value in record.__dict__.items():
            if key not in _RESERVED and key not in payload and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def setup_logger(name: Optional[str] = None, level: Optional[str] = None) -> logging.Logger:
    """Configure the root logger once and return ``name``'s logger.

    The Lambda runtime pre-installs a plain-text handler on the root logger;
    its formatter is replaced rather than adding a second handler, which would
    double every log line. ``LOG_FORMAT`` is read on every call so tests (and
    a changed Lambda configuration) take effect without a module reload.
    """
    root = logging.getLogger()
    effective = (level or os.environ.get("LOG_LEVEL", "INFO")).strip().upper() or "INFO"
    root.setLevel(effective if effective in logging.getLevelNamesMapping() else "INFO")
    use_json = os.environ.get("LOG_FORMAT", "json").strip().lower() == "json"
    formatter: logging.Formatter = JsonFormatter() if use_json else logging.Formatter(_PLAIN_FORMAT)
    if root.handlers:
        for handler in root.handlers:
            handler.setFormatter(formatter)
    else:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root.addHandler(handler)
    # botocore at DEBUG logs signed headers and request bodies; keep it quiet.
    for noisy in ("botocore", "boto3", "urllib3", "s3transfer"):
        logging.getLogger(noisy).setLevel(max(root.level, logging.INFO))
    return logging.getLogger(name) if name else root
