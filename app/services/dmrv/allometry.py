"""Allometric biomass models, applied only as explicitly registered, cited equations.

SaveGeo ships **no built-in coefficients**. An equation is data supplied with a
citation and the range of tree sizes it was fitted on; a tree outside that range,
or missing an input the equation needs, is an error and never an extrapolation.
Which equation is appropriate for a species or ecosystem is a methodology
decision for a carbon expert, not something this module infers.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

Form = Literal["power_dbh", "power_dbh2h", "quadratic_log_dbh", "rho_d2h_power"]

_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "power_dbh": ("a", "b"),  # B = a * D**b
    "power_dbh2h": ("a", "b"),  # B = a * (D**2 * H)**b
    "quadratic_log_dbh": ("a", "b", "c"),  # B = exp(a + b*ln D + c*(ln D)**2)
    "rho_d2h_power": ("a", "b"),  # B = a * (rho * D**2 * H)**b ; rho = wood density g/cm3
}
UNIT = "kg_dry_matter_per_tree"  # D in cm, H in m


class AllometryError(ValueError):
    """Raised with a stable ``code`` so callers can report why a tree was not computed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AllometricModel:
    id: str
    form: str
    params: tuple[tuple[str, float], ...]
    dbh_cm_min: float
    dbh_cm_max: float
    height_m_min: float | None
    height_m_max: float | None
    citation: str
    scope: str

    @classmethod
    def create(
        cls, *, id: str, form: str, params: dict[str, float], dbh_cm_min: float, dbh_cm_max: float,
        citation: str, scope: str, height_m_min: float | None = None, height_m_max: float | None = None,
    ) -> "AllometricModel":
        if form not in _REQUIRED_PARAMS:
            raise AllometryError("unknown_form", f"Bentuk persamaan tidak dikenal: {form}")
        needed = _REQUIRED_PARAMS[form]
        if set(params) != set(needed):
            raise AllometryError("bad_params", f"Parameter {form} harus tepat {', '.join(needed)}.")
        if not all(math.isfinite(v) for v in params.values()):
            raise AllometryError("bad_params", "Parameter persamaan harus bilangan hingga.")
        if not (0 < dbh_cm_min < dbh_cm_max):
            raise AllometryError("bad_range", "Rentang DBH harus 0 < min < maks.")
        if form == "power_dbh2h" and (height_m_min is None or height_m_max is None or not 0 < height_m_min < height_m_max):
            raise AllometryError("bad_range", "Persamaan berbasis tinggi memerlukan rentang tinggi 0 < min < maks.")
        if len(citation.strip()) < 10 or len(scope.strip()) < 3:
            raise AllometryError("provenance_required", "Sitasi dan cakupan (spesies/ekosistem) wajib diisi.")
        return cls(id, form, tuple(sorted(params.items())), dbh_cm_min, dbh_cm_max, height_m_min, height_m_max,
                   citation.strip(), scope.strip())

    @property
    def requires_height(self) -> bool:
        return self.form in ("power_dbh2h", "rho_d2h_power")

    @property
    def requires_wood_density(self) -> bool:
        return self.form == "rho_d2h_power"

    def as_dict(self) -> dict:
        return {
            "id": self.id, "form": self.form, "params": dict(self.params), "dbh_cm_min": self.dbh_cm_min,
            "dbh_cm_max": self.dbh_cm_max, "height_m_min": self.height_m_min, "height_m_max": self.height_m_max,
            "citation": self.citation, "scope": self.scope, "unit": UNIT,
        }

    def biomass_kg(self, dbh_cm: float | None, height_m: float | None = None,
                   wood_density: float | None = None) -> float:
        """Dry biomass of one tree. Raises ``AllometryError`` rather than extrapolating or guessing."""
        if dbh_cm is None or not math.isfinite(dbh_cm):
            raise AllometryError("dbh_missing", "DBH pohon tidak tersedia.")
        if not self.dbh_cm_min <= dbh_cm <= self.dbh_cm_max:
            raise AllometryError("dbh_out_of_range", f"DBH {dbh_cm} cm di luar rentang {self.dbh_cm_min}-{self.dbh_cm_max} cm.")
        p = dict(self.params)
        if self.form == "power_dbh":
            value = p["a"] * dbh_cm ** p["b"]
        elif self.form == "quadratic_log_dbh":
            ln = math.log(dbh_cm)
            value = math.exp(p["a"] + p["b"] * ln + p["c"] * ln * ln)
        else:
            if height_m is None or not math.isfinite(height_m):
                raise AllometryError("height_missing", "Tinggi pohon tidak tersedia untuk persamaan ini.")
            # The height range is optional for rho_d2h_power: some publications state only a diameter range.
            if height_m <= 0 or (self.height_m_min is not None and height_m < self.height_m_min) \
                    or (self.height_m_max is not None and height_m > self.height_m_max):
                raise AllometryError("height_out_of_range", f"Tinggi {height_m} m di luar rentang {self.height_m_min}-{self.height_m_max} m.")
            if self.requires_wood_density:
                if wood_density is None or not math.isfinite(wood_density) or wood_density <= 0:
                    raise AllometryError("wood_density_missing", "Kerapatan kayu pohon tidak tersedia.")
                value = p["a"] * (wood_density * dbh_cm ** 2 * height_m) ** p["b"]
            else:
                value = p["a"] * (dbh_cm ** 2 * height_m) ** p["b"]
        if not math.isfinite(value) or value < 0:
            raise AllometryError("non_finite_result", "Persamaan menghasilkan nilai yang tidak valid.")
        return value
