# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
emf_metrics.py - CloudWatch metrics through the Embedded Metric Format (EMF).

Printing one EMF JSON line to stdout is enough: Lambda ships it to CloudWatch
Logs and CloudWatch extracts the metrics - no SDK call, no extra permission,
no dependency. The Terraform stacks alarm on these metrics.

Namespace ``ConnectFlowPromotion`` (``METRICS_NAMESPACE`` overrides it),
single dimension ``Function`` = the Lambda function name, so each alarm
targets exactly one function.

Metric names used by the Lambdas (keep in sync with the stacks' alarms):
  exporter: ResourcesExported, ExportFailures, GitPublishFailures, BulkExportIncomplete
  importer: ResourcesImported, ResourcesUnchanged, ResourcesFailed, ResourcesRolledBack,
            LeftoverStubs, UnresolvedReferences
"""

import json
import os
import sys
import time
from typing import Dict, Optional

DEFAULT_NAMESPACE = "ConnectFlowPromotion"


def emit(metrics: Dict[str, float], function_name: Optional[str] = None, stream=None) -> Optional[str]:
    """Print one EMF record with ``metrics`` (name -> count). Returns the line, or None when empty.

    Never raises: metrics are diagnostics and must not fail an export or import.
    """
    try:
        values = {name: float(value) for name, value in (metrics or {}).items() if value is not None}
        if not values:
            return None
        function = function_name or os.environ.get("AWS_LAMBDA_FUNCTION_NAME") or "local"
        record = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": os.environ.get("METRICS_NAMESPACE") or DEFAULT_NAMESPACE,
                        "Dimensions": [["Function"]],
                        "Metrics": [{"Name": name, "Unit": "Count"} for name in sorted(values)],
                    }
                ],
            },
            "Function": function,
        }
        record.update(values)
        line = json.dumps(record, separators=(",", ":"))
        print(line, file=stream or sys.stdout, flush=True)
        return line
    except Exception:  # noqa: BLE001 - metrics are best-effort
        return None
