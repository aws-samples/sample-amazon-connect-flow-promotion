# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Git Publisher for Contact Flow Importer

Optional push of the imported (target-resolved) artifact back to Git, as an
audit trail of what each environment actually runs. Disabled unless
``BITBUCKET_PUSH_ENABLED=true``; delegates to the exporter's
``bitbucket_publisher`` when it is bundled in the ZIP so there is exactly one
Git implementation (proxy / CA / CAPTCHA handling included). Never raises.
"""

import logging
import os
from typing import Any, Dict

logger = logging.getLogger(__name__)


def _build_payload(document: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    """Wrapped-format payload for ``bitbucket_publisher`` (same shape the exporter writes)."""
    return {
        "resource_name": document.get("resource_name"),
        "contact_flow_type": document.get("type"),
        "description": document.get("description", ""),
        "content": result.get("content", document.get("content")),
        "module_settings": document.get("module_settings"),
        "external_invocation_configuration": document.get("external_invocation_configuration"),
    }


def push_imported_flow_to_git(document: Dict[str, Any], result: Dict[str, Any]) -> Dict[str, Any]:
    """Push the imported artifact under ``{TARGET_ENV}/{name}``. Never raises."""
    if os.environ.get("BITBUCKET_PUSH_ENABLED", "false").strip().lower() not in ("true", "1", "yes", "on"):
        return {"success": False, "skipped": True, "reason": "push_disabled"}
    try:
        import bitbucket_publisher  # bundled from contact-flow-exporter/src when enabled
    except ImportError:
        logger.warning("BITBUCKET_PUSH_ENABLED but bitbucket_publisher is not bundled; skipping")
        return {"success": False, "skipped": True, "reason": "publisher_not_bundled"}
    target_env = os.environ.get("TARGET_ENV", "")
    try:
        return bitbucket_publisher.push_to_bitbucket(
            document.get("resource_type", "contact_flow"),
            f"{target_env}/{document.get('resource_name')}",
            _build_payload(document, result),
            os.environ.get("TARGET_INSTANCE_ID", ""),
            target_env,
        )
    except Exception as exc:  # noqa: BLE001 - must never raise
        logger.error("Git push of imported %s failed: %s", document.get("resource_name"), exc)
        return {"success": False, "error": str(exc)}
