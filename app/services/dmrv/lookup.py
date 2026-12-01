"""Typed lookups for rows that must exist once access has been authorized."""
from __future__ import annotations

from typing import TypeVar

from app.services.dmrv.errors import DmrvError

T = TypeVar("T")


def require_row(row: T | None, label: str = "Data") -> T:
    """Return ``row`` or answer 404 instead of failing later on ``None``."""
    if row is None:
        raise DmrvError(404, "not_found", f"{label} tidak ditemukan.")
    return row
