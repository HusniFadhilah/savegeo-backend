"""Request body for the stratified carbon estimate."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from app.schemas.dmrv import _Strict


class AllometricModelIn(_Strict):
    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    form: Literal["power_dbh", "power_dbh2h", "quadratic_log_dbh", "rho_d2h_power"]
    params: dict[str, float]
    dbh_cm_min: float = Field(gt=0)
    dbh_cm_max: float = Field(gt=0)
    height_m_min: float | None = Field(default=None, gt=0)
    height_m_max: float | None = Field(default=None, gt=0)
    citation: str = Field(min_length=10, max_length=1000)
    scope: str = Field(min_length=3, max_length=500)


class WoodDensityValue(_Strict):
    value: float = Field(gt=0, lt=2)
    source: str = Field(min_length=10, max_length=1000)


class WoodDensityIn(_Strict):
    """Where per-species wood density comes from. Nothing is assumed for an unmatched species."""

    use_gwdd_2009: bool
    region: str | None = Field(default=None, max_length=64)  # e.g. "South-East Asia (tropical)"; None = all records
    allow_genus_mean: bool = False
    overrides: dict[str, WoodDensityValue] = Field(default_factory=dict, max_length=500)  # species name -> value


class StratumIn(_Strict):
    key: str = Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    name: str | None = Field(default=None, max_length=128)
    area_ha: float = Field(gt=0)
    plot_codes: list[str] = Field(min_length=1, max_length=500)


class CoordinateException(_Strict):
    """A recorded decision to use a plot despite a coordinate error."""

    plot_code: str = Field(min_length=1, max_length=64)
    code: Literal["outside_boundary", "lat_lon_swapped", "duplicate_coordinates", "coordinate_conflict"]
    reason: str = Field(min_length=20, max_length=1000)


class StratifiedEstimateRequest(_Strict):
    monitoring_period_id: str = Field(min_length=1, max_length=36)
    strata: list[StratumIn] = Field(min_length=1, max_length=50)
    # No default on purpose: the confidence level is a methodology choice the caller states.
    confidence_level: float = Field(json_schema_extra={"enum": [0.8, 0.9, 0.95]})
    biomass_source: Literal["reported", "allometric"]
    allometric_model: AllometricModelIn | None = None
    allometric_model_id: str | None = Field(default=None, max_length=64)  # entry of the built-in library
    wood_density: WoodDensityIn | None = None
    carbon_fraction: float | None = Field(default=None, gt=0, lt=1)
    area_tolerance: float = Field(default=0.01, ge=0, le=0.1)
    coordinate_tolerance_m: float = Field(default=20.0, ge=0, le=500)
    coordinate_exceptions: list[CoordinateException] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def _consistent(self):
        if self.confidence_level not in (0.8, 0.9, 0.95):
            raise ValueError("confidence_level harus 0.8, 0.9, atau 0.95.")
        keys = [s.key for s in self.strata]
        if len(set(keys)) != len(keys):
            raise ValueError("kunci strata harus unik")
        codes = [c for s in self.strata for c in s.plot_codes]
        if len(set(codes)) != len(codes):
            raise ValueError("satu plot tidak boleh berada di lebih dari satu strata atau dua kali")
        given = (self.allometric_model is not None) + (self.allometric_model_id is not None)
        if self.biomass_source == "allometric" and given != 1:
            raise ValueError("biomass_source=allometric memerlukan tepat satu: allometric_model atau allometric_model_id")
        if self.biomass_source == "reported" and (given or self.wood_density is not None):
            raise ValueError("model alometrik dan kerapatan kayu hanya boleh diisi bila biomass_source=allometric")
        return self
