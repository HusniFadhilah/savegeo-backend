"""Small runtime-checked narrowing helpers for loosely typed JSON-like values."""
from __future__ import annotations

from typing import Any


def as_mapping(value: object) -> dict[str, Any]:
    """Return ``value`` when it is a dict, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def as_mapping_or_none(value: object) -> dict[str, Any] | None:
    """Return ``value`` when it is a dict, otherwise ``None``."""
    return value if isinstance(value, dict) else None


def as_list(value: object) -> list[Any]:
    """Return ``value`` when it is a list, otherwise an empty list."""
    return value if isinstance(value, list) else []


def rows_affected(result: Any) -> int:
    """Rows changed by an UPDATE/DELETE executed through ``Session.execute``.

    ``Session.execute`` is typed as ``Result``, but DML statements return a
    ``CursorResult`` that carries ``rowcount``.
    """
    return int(result.rowcount)
