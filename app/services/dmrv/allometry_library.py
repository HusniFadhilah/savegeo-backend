"""Equations whose coefficients were read from the publication itself.

An entry here is *available*, not *selected*: the caller names it, and a carbon expert
has to justify it for the project. VM0047 v1.1 ranks forest-type and ecoregion-specific
equations above global ones, and requires a global equation to have been developed or
validated with destructive samples from the project's ecoregion or Holdridge life zone.

Not included because the coefficients could not be checked against an accessible primary
text on 2026-12-07: Komiyama et al. 2005 (mangroves), the Indonesian equation monograph of
Krisnawati et al. 2012, SNI 7724:2019.
"""
from __future__ import annotations

from typing import TypedDict

from app.services.dmrv.allometry import AllometricModel, AllometryError


class _LibraryEntry(TypedDict):
    id: str
    form: str
    params: dict[str, float]
    dbh_cm_min: float
    dbh_cm_max: float
    citation: str
    scope: str


_ENTRIES: dict[str, _LibraryEntry] = {
    "chave2014_eq4": {
        "id": "chave2014_eq4",
        "form": "rho_d2h_power",  # AGB(kg) = 0.0673 * (rho * D^2 * H)^0.976 ; D cm, H m, rho g/cm3
        "params": {"a": 0.0673, "b": 0.976},
        "dbh_cm_min": 5.0,
        "dbh_cm_max": 212.0,
        "citation": (
            "Chave, J. et al. (2014). Improved allometric models to estimate the aboveground biomass of tropical "
            "trees. Global Change Biology 20(10): 3177-3190. https://doi.org/10.1111/gcb.12629 (Eq. 4)"
        ),
        "scope": "Pantropical, 4004 destructively harvested trees with trunk diameter 5-212 cm; not for mangrove-specific use",
    },
}


def get(model_id: str) -> AllometricModel:
    entry = _ENTRIES.get(model_id)
    if entry is None:
        raise AllometryError("unknown_library_model", f"Persamaan pustaka tidak dikenal: {model_id}")
    return AllometricModel.create(**entry)


def listing() -> list[dict]:
    return [get(model_id).as_dict() for model_id in sorted(_ENTRIES)]
