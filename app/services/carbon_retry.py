"""Recover read-only carbon computations after transient upstream disconnects."""

import logging
import re
import time
from collections.abc import Callable
from typing import TypeVar

import requests

logger = logging.getLogger(__name__)
T = TypeVar("T")
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_RETRYABLE_UPSTREAM_ERRORS = (
    "429", "too many requests", "rate limit", "quota exceeded",
    "too many concurrent aggregations",
    "temporarily unavailable", "service unavailable", "upstream unavailable",
    "upstream error", "internal error", "internal server error",
    "deadline exceeded", "deadline_exceeded", "timed out", "connection reset", "backend error",
)
_RETRYABLE_HTTP_ERROR = re.compile(
    r"\b(?:http(?:\s+(?:status|error))?|status(?:\s+code)?|service\s+error|error\s+code|response)"
    r"\s*[:=]?\s*(?:500|502|503|504)\b"
)


def _is_rate_limited(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 429:
        return True
    message = str(exc).lower()
    return any(token in message for token in (
        "429", "too many requests", "rate limit", "quota exceeded",
        "too many concurrent aggregations",
    ))


def _is_transient_upstream_error(exc: Exception) -> bool:
    """Recognize temporary EE/API outages without retrying invalid requests."""
    raw_status: object = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    status: int | None = None
    if isinstance(raw_status, int):
        status = raw_status
    elif isinstance(raw_status, str):
        try:
            status = int(raw_status)
        except ValueError:
            pass
    if status in _RETRYABLE_STATUS_CODES:
        return True
    code = str(getattr(exc, "code", "")).lower()
    if code in {"unavailable", "deadline_exceeded", "internal"}:
        return True
    message = str(exc).lower()
    return bool(_RETRYABLE_HTTP_ERROR.search(message)) or any(
        token in message for token in _RETRYABLE_UPSTREAM_ERRORS
    )


def run_carbon_with_retry(operation: Callable[[], T], *, job_id: str) -> T:
    # Retry transient network and Earth Engine throttling failures inside the
    # existing job, without creating duplicate jobs or provenance records.
    for attempt in range(3):
        try:
            return operation()
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == 2:
                raise
            delay = 2 ** attempt
            # Exception messages can include credential URLs; log only the type.
            logger.warning(
                "Carbon job %s transient %s; retry %d/2 in %ss",
                job_id, type(exc).__name__, attempt + 1, delay,
            )
            time.sleep(delay)
        except Exception as exc:
            if attempt == 2 or not _is_transient_upstream_error(exc):
                raise
            delay = (5, 15)[attempt] if _is_rate_limited(exc) else (2, 5)[attempt]
            logger.warning(
                "Carbon job %s saw a transient upstream error (%s); retry %d/2 in %ss",
                job_id, type(exc).__name__, attempt + 1, delay,
            )
            time.sleep(delay)
    raise AssertionError("Unreachable retry state")
