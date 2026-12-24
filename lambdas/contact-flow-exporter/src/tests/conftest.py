# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
conftest.py — Shared fixtures for the Contact Flow Exporter test-suite

Puts ``src/`` on the import path (the Lambda ZIP has no package root), pins a
baseline environment and resets every module-level singleton between tests.
Without the reset, a Connect/S3 client or resolver cached by one test leaks
into the next and tests pass or fail depending on execution order.
"""

import os
import sys
from typing import Dict, Optional

import pytest

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

IID = "11111111-2222-3333-4444-555555555555"
OTHER_IID = "99999999-8888-7777-6666-555555555555"
ACCT = "123456789012"
REGION = "us-east-1"


class FakeResolver:
    """In-memory resolver: ``{resource_type: {uuid: name}}``."""

    def __init__(self, maps: Optional[Dict[str, Dict[str, str]]] = None) -> None:
        self.maps = maps or {}
        self.calls = []

    def resolve(self, resource_type: str, resource_id: str) -> Optional[str]:
        self.calls.append((resource_type, resource_id))
        return self.maps.get(resource_type, {}).get(resource_id)

    def get_map(self, resource_type: str) -> Dict[str, str]:
        return self.maps.get(resource_type, {})

    def load_errors(self) -> Dict[str, str]:
        return {}


def connect_arn(segment: str, rid: str, iid: str = IID) -> str:
    return f"arn:aws:connect:{REGION}:{ACCT}:instance/{iid}/{segment}/{rid}"


def _reset_singletons() -> None:
    import bitbucket_publisher
    import bulk_exporter
    import connect_api_client
    import data_table_resolver
    import flow_exporter

    bulk_exporter._LAMBDA_CLIENT = None
    connect_api_client._CONNECT_CLIENT = None
    connect_api_client._S3_CLIENT = None
    flow_exporter._S3_CLIENT = None
    bitbucket_publisher._REPO_CACHE.update({"repo": None, "path": None, "url": None})
    bitbucket_publisher._CREDENTIALS.update({"username": None, "secret": None, "header": None})
    bitbucket_publisher._credentials_loaded = False
    data_table_resolver._clear_resolver_cache()


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    """Baseline environment + reset every module-level cache between tests."""
    monkeypatch.setenv("AWS_REGION", REGION)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("S3_BUCKET", "export-bucket")
    monkeypatch.setenv("INFRA_ENV", "dev01")
    monkeypatch.setenv("BITBUCKET_PUSH_ENABLED", "false")
    monkeypatch.setenv("BITBUCKET_LOCAL_REPO_PATH", str(tmp_path / "clone"))
    for var in (
        "STRICT_ARN_SUBSTITUTION",
        "ENABLE_ARN_SUBSTITUTION",
        "MIRROR_DELETIONS",
        "BITBUCKET_BASE_URL",
        "BITBUCKET_PROJECT",
        "BITBUCKET_REPO",
        "BITBUCKET_PAT",
        "BITBUCKET_AUTH_SECRET_NAME",
        "BITBUCKET_SSL_VERIFY",
        "BULK_EXPORT_TRIGGER_NAME",
        "MODULE_BULK_EXPORT_TRIGGER_NAME",
        "VIEW_BULK_EXPORT_TRIGGER_NAME",
        "CONNECT_INSTANCE_ID",
        "AWS_LAMBDA_FUNCTION_NAME",
        "BULK_EXPORT_CONTINUATION",
        "GIT_PUBLISH_REQUIRED",
        "ARCHIVE_ROOT",
        "ARCHIVE_SUPERSEDED_EXPORTS",
        "METRICS_NAMESPACE",
        "CODECOMMIT_REPOSITORY",
    ):
        monkeypatch.delenv(var, raising=False)
    # _setup_proxy_environment() writes these at import time; register them so
    # monkeypatch restores whatever a test (or the import) leaves behind.
    for var in ("NO_PROXY", "no_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        if var in os.environ:
            monkeypatch.setenv(var, os.environ[var])
        else:
            monkeypatch.setenv(var, "")  # records "unset" so teardown removes it again
            monkeypatch.delenv(var)
    _reset_singletons()
    yield
    _reset_singletons()


@pytest.fixture
def no_sleep(monkeypatch):
    import retry_utils

    monkeypatch.setattr(retry_utils.time, "sleep", lambda _s: None)
