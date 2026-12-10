"""Encrypt secret ``system_config`` values at rest (finding R-9).

Provider API keys and key-pool entries used to sit in ``system_config.value`` as
plain text. They are now sealed with the operator keyring (AES-256-GCM, bound to
the config key) and carry the ``enc:v1:`` prefix. Reading is backward compatible:
a value without the prefix is a legacy plaintext row and is returned as is until
``scripts/encrypt_config_secrets.py --apply`` seals it.
"""
from __future__ import annotations

import base64
import logging

from app.core import secret_encryption
from app.core.config import get_settings

PREFIX = "enc:v1:"
logger = logging.getLogger(__name__)


def _purpose(key: str) -> str:
    return "system-config:" + key


def is_sealed(stored: str | None) -> bool:
    return bool(stored) and str(stored).startswith(PREFIX)


def seal(key: str, plaintext: str) -> str:
    """Return the sealed form; production never falls back to plaintext."""
    if not plaintext or is_sealed(plaintext):
        return plaintext
    try:
        envelope = secret_encryption.encrypt(plaintext.encode("utf-8"), purpose=_purpose(key))
    except secret_encryption.SecretEncryptionError:
        # SMTP credentials must never fall back to plaintext, even in local or
        # test deployments: they authorize password-reset delivery for accounts.
        if key == "mail.password" or get_settings().app_env in {"production", "staging"}:
            raise
        return plaintext  # development/tests without a keyring keep working
    return PREFIX + base64.urlsafe_b64encode(envelope).decode("ascii")


def _remember(key: str, value: str | None) -> None:
    """Every credential read from the database is registered for log redaction (finding M-3)."""
    from app.core import logging_security

    if value and logging_security.looks_secret(key):
        logging_security.register_secrets(value)


def unseal(key: str, stored: str | None) -> str | None:
    """Return the usable value. An unreadable envelope reads as unset, never as an error."""
    if not is_sealed(stored):
        _remember(key, stored)
        return stored
    try:
        envelope = base64.urlsafe_b64decode(str(stored)[len(PREFIX):].encode("ascii"))
        value = secret_encryption.decrypt(envelope, purpose=_purpose(key)).decode("utf-8")
        _remember(key, value)
        return value
    except (secret_encryption.SecretEncryptionError, ValueError, UnicodeError):
        logger.error("Sealed config value could not be opened key=%s", key)
        return ""
