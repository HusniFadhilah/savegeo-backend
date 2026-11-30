"""Regression test: secret redaction must not break Uvicorn access log records."""

from __future__ import annotations

import logging

from uvicorn.logging import AccessFormatter

from app.core.logging_security import SecretRedactingFilter


def _access_record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("172.18.0.1:42960", "GET", path, "1.1", 200), None,
    )


def test_access_record_still_formats_after_redaction_and_hides_query_token():
    record = _access_record("/api/auth/reset?token=abc123secret&x=1")
    assert SecretRedactingFilter().filter(record) is True
    text = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(record)
    assert '"GET /api/auth/reset?token=[REDACTED]&x=1 HTTP/1.1" 200' in text
    assert "abc123secret" not in text


def test_other_records_are_still_flattened_and_redacted():
    record = logging.LogRecord("app", logging.ERROR, __file__, 1, "call failed: Bearer %s", ("abcdefghijklmnop12345",), None)
    SecretRedactingFilter().filter(record)
    assert record.args == ()
    assert "abcdefghijklmnop12345" not in logging.Formatter("%(message)s").format(record)
