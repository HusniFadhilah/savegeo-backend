"""Redact credentials from application log messages and exception traces."""
from __future__ import annotations

import logging
import re
import threading
import traceback
from urllib.parse import quote


_PATTERNS = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/@\s:]+(?::[^/@\s]*)?@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)([?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|signature|sig|client[_-]?secret|x-amz-signature|x-amz-security-token|x-goog-signature)=)[^&#\s]*"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret|token|signature)\b(\s*[:=]\s*)(['\"]?)[^\s,'\";&]+"), r"\1\2[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_ACCESS_KEY]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?-----END [^-\r\n]*PRIVATE KEY-----", re.DOTALL), "[REDACTED_PRIVATE_KEY]"),
)


# Credentials the process actually holds (provider keys, tokens, passwords). Patterns can only
# recognise a secret by its shape or by a nearby keyword; a provider that echoes a rejected key in
# a sentence ("Incorrect API key provided: ...") defeats both, so the exact values are removed too.
MIN_SECRET_LENGTH = 8
MAX_REGISTERED_SECRETS = 512
_SECRET_NAME = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|credential|private[_-]?key|map[_-]?key)")
_registered: dict[str, str] = {}
_ordered: tuple[str, ...] = ()  # longest first, rebuilt only when a secret is added
_registered_lock = threading.Lock()


_NOT_A_VALUE = re.compile(r"(?i)_(name|url|uri|path|header|cookie|algorithm|type|enabled|minutes|seconds|days|label|scope)$")


def looks_secret(name: str) -> bool:
    """True for setting names that hold a credential; names of cookies, URLs, or lifetimes do not."""
    return bool(_SECRET_NAME.search(name or "")) and not _NOT_A_VALUE.search(name or "")


def register_secret(value: object) -> None:
    """Remember a credential so its exact value (and URL-encoded form) is removed from every log line."""
    if not isinstance(value, str):
        return
    text = value.strip()
    if len(text) < MIN_SECRET_LENGTH or text.startswith(("[REDACTED", "enc:v1:")):
        return
    with _registered_lock:
        if len(_registered) >= MAX_REGISTERED_SECRETS and text not in _registered:
            return
        for variant in {text, quote(text, safe=""), quote(text)}:
            if len(variant) >= MIN_SECRET_LENGTH:
                _registered[variant] = "[REDACTED_SECRET]"
        _rebuild_order()


def register_secrets(values: object) -> None:
    """Register every line of a multi-value setting (key pools are newline-separated)."""
    if isinstance(values, str):
        for line in re.split(r"[\r\n,]+", values):
            register_secret(line)


def _rebuild_order() -> None:
    global _ordered
    _ordered = tuple(sorted(_registered, key=len, reverse=True))


def clear_registered_secrets() -> None:
    with _registered_lock:
        _registered.clear()
        _rebuild_order()


def registered_secret_count() -> int:
    return len(_registered)


def redact_log_text(value: str) -> str:
    for secret in _ordered:
        if secret in value:
            value = value.replace(secret, "[REDACTED_SECRET]")
    for pattern, replacement in _PATTERNS:
        value = pattern.sub(replacement, value)
    return value


class SecretRedactingFilter(logging.Filter):
    """Sanitize formatted message arguments and traceback text before handlers emit them."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if (
                record.name == "uvicorn.access"
                and isinstance(record.args, tuple)
                and len(record.args) == 5
            ):
                # Uvicorn's formatter unpacks (client, method, path, http_version, status)
                # from ``args``. Flattening them into ``msg`` would raise ValueError for
                # every request, so redact each string argument in place instead.
                record.args = tuple(
                    redact_log_text(arg) if isinstance(arg, str) else arg for arg in record.args
                )
            else:
                record.msg = redact_log_text(record.getMessage())
                record.args = ()
        except Exception:  # noqa: BLE001 - a logging safeguard must never disrupt request handling
            record.msg = "Log message omitted because it could not be sanitized"
            record.args = ()
        if record.exc_info:
            try:
                record.exc_text = redact_log_text("".join(traceback.format_exception(*record.exc_info)))
                record.exc_info = None
            except Exception:  # noqa: BLE001
                record.exc_text = "Exception details omitted because they could not be sanitized"
                record.exc_info = None
        if record.stack_info:
            record.stack_info = redact_log_text(record.stack_info)
        return True


def install_secret_redaction() -> None:
    """Attach the filter to configured handlers, including Uvicorn's handlers."""
    filter_instance = SecretRedactingFilter()
    root = logging.getLogger()
    loggers = [root]
    loggers.extend(
        value for value in logging.Logger.manager.loggerDict.values()
        if isinstance(value, logging.Logger)
    )
    seen: set[int] = set()
    for logger in loggers:
        for handler in logger.handlers:
            if id(handler) not in seen:
                handler.addFilter(filter_instance)
                seen.add(id(handler))

