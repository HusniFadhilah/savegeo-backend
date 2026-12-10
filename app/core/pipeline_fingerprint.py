"""Fingerprint of the code that produces analysis numbers.

Cache keys and analysis snapshots carry it so that a changed algorithm, mask or data
source never reuses an older result, even when nobody raised the product version. It
hashes source files rather than relying on a hand-maintained version constant, so it
errs towards recomputing: any edit inside these packages changes it.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

_APP = Path(__file__).resolve().parents[1]
PACKAGES = ("services", "inference", "providers", "registries")


@lru_cache(maxsize=1)
def pipeline_fingerprint() -> str:
    digest = hashlib.sha256()
    for package in PACKAGES:
        for path in sorted((_APP / package).rglob("*.py")):
            digest.update(path.relative_to(_APP).as_posix().encode())
            digest.update(b"\0")
            digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
            digest.update(b"\0")
    return digest.hexdigest()
