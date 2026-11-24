# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""
Retry utilities with exponential backoff for handling rate limiting

Connect's control-plane APIs throttle aggressively (low single-digit TPS on
many List*/Describe* calls). A bulk export issues hundreds of calls in a tight
loop, so every Connect call is wrapped with ``retry_with_backoff``. Retrying
only *transient* failures matters just as much: retrying a validation error
merely multiplies the latency of a failure that will never succeed.

Responsibilities:
  - RetryConfig            : back-off parameters; validates itself, computes delays
  - is_retryable_error     : classify throttling / timeout / 5xx as transient
  - retry_operation        : call a function with retries (ad-hoc use)
  - retry_with_backoff     : decorator form, bare or parameterised
"""

import functools
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, FrozenSet, Optional, TypeVar

from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

logger = logging.getLogger(__name__)
#: Retry jitter only (not security-sensitive). SystemRandom so no scanner has to be told that.
_JITTER = secrets.SystemRandom()

F = TypeVar("F", bound=Callable[..., Any])

#: Error codes that indicate a transient condition worth retrying.
RETRYABLE_ERROR_CODES: FrozenSet[str] = frozenset(
    {
        "TooManyRequestsException",
        "ThrottlingException",
        "Throttling",
        "ThrottledException",
        "RequestLimitExceeded",
        "RequestTimeout",
        "RequestTimeoutException",
        "ServiceUnavailable",
        "ServiceUnavailableException",
        "InternalServiceException",
        "InternalFailure",
        "InternalServerError",
        "SlowDown",
    }
)

#: Network-level exceptions raised by botocore before any HTTP status exists.
_RETRYABLE_EXCEPTION_TYPES = (
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)


@dataclass
class RetryConfig:
    """Back-off parameters.

    Defaults are tuned for Connect: ~5 attempts spanning roughly 15 seconds,
    which comfortably rides out a throttling burst without approaching the
    Lambda timeout.
    """

    max_attempts: int = 5
    initial_delay: float = 0.5
    max_delay: float = 8.0
    backoff_factor: float = 2.0
    jitter: bool = True
    retryable_codes: FrozenSet[str] = field(default_factory=lambda: RETRYABLE_ERROR_CODES)

    def __post_init__(self) -> None:
        """Reject configurations that would never call, or sleep negatively."""
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.initial_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be non-negative")
        if self.backoff_factor < 1:
            raise ValueError("backoff_factor must be >= 1")

    def delay_for(self, attempt: int) -> float:
        """Exponential delay for ``attempt`` (1-based), capped, with optional full jitter.

        Full jitter (uniform 0..cap) spreads concurrent Lambda invocations
        apart, which is what actually relieves a shared throttle bucket;
        fixed exponential delays make every caller retry in lock-step.
        """
        cap = min(self.max_delay, self.initial_delay * (self.backoff_factor ** (attempt - 1)))
        if self.jitter:
            return _JITTER.uniform(0, cap)
        return cap


DEFAULT_RETRY_CONFIG = RetryConfig()


def _error_code(exc: BaseException) -> str:
    """AWS error code of a ClientError (empty string for anything else)."""
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) or {}
        return str(error.get("Code", ""))
    return ""


def _status_code(exc: BaseException) -> Optional[int]:
    """HTTP status of a ClientError, when the SDK recorded one."""
    if not isinstance(exc, ClientError):
        return None
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def is_retryable_error(exc: BaseException, config: Optional[RetryConfig] = None) -> bool:
    """Return True when ``exc`` represents a transient failure.

    5xx responses are retried regardless of error code because AWS services do
    not always populate a meaningful code on internal failures. Network-level
    failures (connection reset, read timeout) are retried too: in a VPC behind
    a proxy they are by far the most common transient error.
    """
    codes = (config or DEFAULT_RETRY_CONFIG).retryable_codes
    if isinstance(exc, _RETRYABLE_EXCEPTION_TYPES):
        return True
    if isinstance(exc, ClientError):
        if _error_code(exc) in codes:
            return True
        status = _status_code(exc)
        return status is not None and status >= 500
    # Some SDK paths surface throttling as a plain exception subclass name.
    return type(exc).__name__ in codes


def retry_operation(
    func: Callable[..., Any],
    *args: Any,
    config: Optional[RetryConfig] = None,
    operation_name: Optional[str] = None,
    **kwargs: Any,
) -> Any:
    """Call ``func`` with retries; re-raise the last error when exhausted.

    Exposed separately from the decorator so callers can retry ad-hoc
    callables (e.g. a single paginator page, or a bound method of a client
    passed in by the caller) without defining a wrapper function.
    """
    cfg = config or DEFAULT_RETRY_CONFIG
    name = operation_name or getattr(func, "__name__", "operation")
    attempt = 0
    while True:
        attempt += 1
        try:
            return func(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - classified below
            if attempt >= cfg.max_attempts or not is_retryable_error(exc, cfg):
                if attempt > 1:
                    logger.error("%s failed after %s attempt(s): %s", name, attempt, exc)
                raise
            delay = cfg.delay_for(attempt)
            logger.warning(
                "%s transient failure (attempt %s/%s, %s), retrying in %.2fs: %s",
                name,
                attempt,
                cfg.max_attempts,
                _error_code(exc) or type(exc).__name__,
                delay,
                exc,
            )
            time.sleep(delay)


def retry_with_backoff(
    _func: Optional[F] = None,
    *,
    config: Optional[RetryConfig] = None,
    max_attempts: Optional[int] = None,
    initial_delay: Optional[float] = None,
    max_delay: Optional[float] = None,
) -> Any:
    """Decorator form of :func:`retry_operation`.

    Usable bare (``@retry_with_backoff``) or parameterised
    (``@retry_with_backoff(max_attempts=3)``) so call sites stay terse.
    Overrides are merged onto ``config`` (or the default) once, at decoration
    time, so the per-call cost is a single function call.
    """
    base = config or DEFAULT_RETRY_CONFIG
    effective = RetryConfig(
        max_attempts=max_attempts if max_attempts is not None else base.max_attempts,
        initial_delay=initial_delay if initial_delay is not None else base.initial_delay,
        max_delay=max_delay if max_delay is not None else base.max_delay,
        backoff_factor=base.backoff_factor,
        jitter=base.jitter,
        retryable_codes=base.retryable_codes,
    )

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return retry_operation(func, *args, config=effective, operation_name=func.__name__, **kwargs)

        return wrapper  # type: ignore[return-value]

    if _func is not None:
        return decorator(_func)
    return decorator
