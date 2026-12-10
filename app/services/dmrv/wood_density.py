"""Wood density lookup in the Global Wood Density Database (2009, CC0).

No silent fallback: a species that is not found stays unresolved unless the caller
explicitly allows a genus mean or supplies a sourced value for it. Provenance of the
data file is in ``app/data/dmrv/wood_density_gwdd_2009.README.md``.
"""
from __future__ import annotations

import csv
import math
from functools import lru_cache
from pathlib import Path

DATASET = "gwdd_2009"
DOI = "10.5061/dryad.234"
SHA256 = "f0cdda80b532b71168bb083af73bce28b4c00696c8a4667d285e38597c09e4b9"
_PATH = Path(__file__).resolve().parents[2] / "data" / "dmrv" / "wood_density_gwdd_2009.csv"


def species_key(name: str | None) -> str | None:
    """``"Pometia pinnata J.R.Forst."`` -> ``"pometia pinnata"``; a genus alone has no species key."""
    parts = (name or "").replace(" x ", " ").split()
    if len(parts) < 2 or parts[1].lower().rstrip(".") in {"sp", "spp"}:
        return None
    return f"{parts[0]} {parts[1]}".lower()


@lru_cache(maxsize=1)
def _records() -> tuple[tuple[str, str, float, str], ...]:
    with _PATH.open(encoding="utf-8", newline="") as handle:
        return tuple(
            (key, key.split()[0], float(row["wood_density_g_cm3"]), row["region"].casefold())
            for row in csv.DictReader(handle)
            if (key := species_key(row["binomial"]))
        )


@lru_cache(maxsize=32)
def _index(region: str | None) -> tuple[dict, dict]:
    wanted = region.casefold() if region else None
    species: dict[str, list[float]] = {}
    genus: dict[str, list[float]] = {}
    for key, genus_name, value, record_region in _records():
        if wanted is None or record_region == wanted:
            species.setdefault(key, []).append(value)
            genus.setdefault(genus_name, []).append(value)
    return species, genus


def regions() -> list[str]:
    return sorted({r for *_, r in _records()})


def lookup(name: str | None, *, region: str | None, allow_genus_mean: bool) -> dict | None:
    """Mean of the matching records, with the level it was resolved at, or ``None``."""
    species, genus = _index(region)
    key = species_key(name)
    values, level = (species.get(key), "species") if key else (None, "species")
    if not values and allow_genus_mean:
        parts = (name or "").split()
        values, level = (genus.get(parts[0].casefold()), "genus") if parts else (None, "genus")
    if not values:
        return None
    return {"value": math.fsum(values) / len(values), "level": level, "n_records": len(values)}
