# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
test_retry_utils.py — Tests for back-off, jitter and retryable-error classification

Locks down the throttling behaviour Connect imports depend on: a batch import
of hundreds of resources hits ``TooManyRequestsException`` routinely, and an
early version retried validation errors (``InvalidContactFlowException``) five
times, multiplying the latency of failures that could never succeed. The
multi-pass loop retries content problems at the batch level instead - the
per-call retry must stay limited to transient errors.
"""

import os
import sys

import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SRC not in sys.path:
    sys.path.insert(0, SRC)

import retry_utils  # noqa: E402
from retry_utils import (  # noqa: E402
    DEFAULT_RETRY_CONFIG,
    RetryConfig,
    is_retryable_error,
    retry_operation,
    retry_with_backoff,
)


def _client_error(code: str, status: int = 400) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "Op",
    )


@pytest.fixture
def sleeps(monkeypatch):
    """Record requested sleeps instead of sleeping."""
    recorded = []
    monkeypatch.setattr(retry_utils.time, "sleep", recorded.append)
    return recorded


class _Flaky:
    """Fails ``failures`` times with ``exc`` then returns ``("ok", args, kwargs)``."""

    def __init__(self, failures: int, exc: Exception) -> None:
        self.failures, self.exc, self.calls = failures, exc, 0
        self.__name__ = "flaky"

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return ("ok", args, kwargs)


# --------------------------------------------------------------------------- configuration
def test_config_validation_rejects_nonsense():
    """A zero-attempt or negative-delay config would never call the function or sleep backwards."""
    with pytest.raises(ValueError):
        RetryConfig(max_attempts=0)
    with pytest.raises(ValueError):
        RetryConfig(initial_delay=-1)
    with pytest.raises(ValueError):
        RetryConfig(max_delay=-0.5)
    with pytest.raises(ValueError):
        RetryConfig(backoff_factor=0.5)
    assert DEFAULT_RETRY_CONFIG.max_attempts == 5
    assert "TooManyRequestsException" in DEFAULT_RETRY_CONFIG.retryable_codes


def test_delay_is_exponential_and_capped_without_jitter():
    cfg = RetryConfig(initial_delay=1, max_delay=5, backoff_factor=2, jitter=False)
    assert [cfg.delay_for(n) for n in range(1, 7)] == [1, 2, 4, 5, 5, 5]
    assert cfg.delay_for(0) == 1  # attempt numbers below 1 are clamped


def test_full_jitter_stays_within_cap():
    """Full jitter (0..cap) is what spreads concurrent Lambdas off a shared throttle bucket."""
    cfg = RetryConfig(initial_delay=1, max_delay=4, jitter=True)
    for attempt in range(1, 8):
        cap = min(4, 2 ** (attempt - 1))
        samples = [cfg.delay_for(attempt) for _ in range(60)]
        assert all(0 <= s <= cap for s in samples)
        assert len(set(samples)) > 1


# --------------------------------------------------------------------------- classification
def test_error_code_helper():
    assert retry_utils._error_code(_client_error("ThrottlingException")) == "ThrottlingException"
    assert retry_utils._error_code(ValueError("x")) == ""
    assert retry_utils._error_code(ClientError({}, "Op")) == ""


def test_transient_errors_are_retryable():
    for exc in (
        _client_error("TooManyRequestsException"),
        _client_error("ThrottlingException"),
        _client_error("RequestTimeout"),
        _client_error("SomethingOdd", status=503),
        _client_error("InternalServiceException", status=500),
        EndpointConnectionError(endpoint_url="https://connect"),
        ReadTimeoutError(endpoint_url="https://connect"),
        ConnectTimeoutError(endpoint_url="https://connect"),
    ):
        assert is_retryable_error(exc) is True, exc


def test_permanent_errors_are_not_retryable():
    """Validation and not-found errors are content problems - the batch loop handles them."""
    for exc in (
        _client_error("InvalidRequestException"),
        _client_error("InvalidContactFlowException"),
        _client_error("ResourceNotFoundException", status=404),
        _client_error("DuplicateResourceException", status=409),
        _client_error("AccessDeniedException", status=403),
        ValueError("nope"),
    ):
        assert is_retryable_error(exc) is False, exc
    custom = RetryConfig(retryable_codes=frozenset({"DuplicateResourceException"}))
    assert is_retryable_error(_client_error("DuplicateResourceException", 409), custom) is True


# --------------------------------------------------------------------------- retry_operation
def test_retry_operation_succeeds_after_transient_failures(sleeps):
    func = _Flaky(2, _client_error("ThrottlingException"))
    cfg = RetryConfig(max_attempts=5, initial_delay=1, jitter=False)
    assert retry_operation(func, 1, config=cfg, key="v") == ("ok", (1,), {"key": "v"})
    assert func.calls == 3 and sleeps == [1, 2]


def test_retry_operation_exhausts_and_reraises_last_error(sleeps, caplog):
    func = _Flaky(10, _client_error("TooManyRequestsException"))
    with pytest.raises(ClientError) as raised:
        retry_operation(
            func, config=RetryConfig(max_attempts=3, initial_delay=0, jitter=False), operation_name="list_queues"
        )
    assert raised.value.response["Error"]["Code"] == "TooManyRequestsException"
    assert func.calls == 3 and len(sleeps) == 2
    assert "list_queues failed after 3 attempt(s)" in caplog.text


def test_non_retryable_error_raises_immediately(sleeps):
    func = _Flaky(1, _client_error("InvalidContactFlowException"))
    with pytest.raises(ClientError):
        retry_operation(func)
    assert func.calls == 1 and sleeps == []


# --------------------------------------------------------------------------- decorator
def test_decorator_bare_and_parameterised(sleeps, caplog):
    bare_calls = _Flaky(1, _client_error("ThrottlingException"))
    param_calls = _Flaky(5, _client_error("ThrottlingException"))

    @retry_with_backoff
    def bare():
        """Docstring kept by functools.wraps."""
        return bare_calls()

    @retry_with_backoff(max_attempts=2, initial_delay=0)
    def limited():
        return param_calls()

    assert bare()[0] == "ok"
    with pytest.raises(ClientError):
        limited()
    assert param_calls.calls == 2
    assert bare.__name__ == "bare" and bare.__doc__ == "Docstring kept by functools.wraps."
    assert "bare transient failure (attempt 1/5)" in caplog.text
