"""Request bodies for the VM0047 v1.1 area-based calculations."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from app.schemas.dmrv import _Strict
from app.schemas.dmrv_estimate import AllometricModelIn, CoordinateException, WoodDensityIn

_ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"


class ChangeStratumIn(_Strict):
    key: str = Field(min_length=1, max_length=32, pattern=_ID)
    area_ha: float = Field(gt=0)
    plot_codes_t0: list[str] = Field(min_length=1, max_length=500)
    plot_codes_t: list[str] = Field(min_length=1, max_length=500)


class SourcedRatio(_Strict):
    value: float = Field(ge=0, le=10)
    source: str = Field(min_length=10, max_length=1000)


class StockChangeRequest(_Strict):
    period_t0_id: str = Field(min_length=1, max_length=36)
    period_t_id: str = Field(min_length=1, max_length=36)
    strata: list[ChangeStratumIn] = Field(min_length=1, max_length=50)
    biomass_source: Literal["reported", "allometric"]
    allometric_model: AllometricModelIn | None = None
    allometric_model_id: str | None = Field(default=None, max_length=64)  # entry of the built-in library
    wood_density: WoodDensityIn | None = None
    root_shoot_ratio: SourcedRatio | None = None
    area_tolerance: float = Field(default=0.01, ge=0, le=0.1)
    coordinate_tolerance_m: float = Field(default=20.0, ge=0, le=500)
    coordinate_exceptions: list[CoordinateException] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def _consistent(self):
        keys = [s.key for s in self.strata]
        if len(set(keys)) != len(keys):
            raise ValueError("kunci strata harus unik")
        for attr in ("plot_codes_t0", "plot_codes_t"):
            codes = [c for s in self.strata for c in getattr(s, attr)]
            if len(set(codes)) != len(codes):
                raise ValueError("satu plot tidak boleh berada di lebih dari satu strata atau dua kali")
        if self.period_t0_id == self.period_t_id:
            raise ValueError("periode t0 dan t harus berbeda")
        given = (self.allometric_model is not None) + (self.allometric_model_id is not None)
        if self.biomass_source == "allometric" and given != 1:
            raise ValueError("biomass_source=allometric memerlukan tepat satu: allometric_model atau allometric_model_id")
        if self.biomass_source == "reported" and (given or self.wood_density is not None):
            raise ValueError("model alometrik dan kerapatan kayu hanya boleh diisi bila biomass_source=allometric")
        return self


class ControlPlotIn(_Strict):
    id: str = Field(min_length=1, max_length=64)
    distance: float = Field(ge=0)  # multivariate distance to its project plot
    si: dict[int, float] = Field(min_length=1, max_length=80)  # year relative to project start -> SI


class ProjectPlotIn(_Strict):
    id: str = Field(min_length=1, max_length=64)
    si: dict[int, float] = Field(min_length=1, max_length=80)
    controls: list[ControlPlotIn] = Field(min_length=1, max_length=30)


class SlopeErrorsIn(_Strict):
    se_project: float = Field(gt=0)
    se_control: float = Field(gt=0)
    p_control: float = Field(ge=0, le=1)
    source: str = Field(min_length=10, max_length=1000)


class SiProviderIn(_Strict):
    name: str = Field(min_length=2, max_length=128)
    metric: str = Field(min_length=2, max_length=128)
    metric_validation: str = Field(min_length=10, max_length=1000)  # study or field validation required by A1.5
    delivery_reference: str = Field(min_length=3, max_length=500)  # file/contract the values came from
    declared_verra_vetted: bool


class BenchmarkRequest(_Strict):
    provider: SiProviderIn
    evaluation_year: int = Field(ge=1, le=100)
    covariate_years: list[int] = Field(min_length=3, max_length=20)
    project_plots: list[ProjectPlotIn] = Field(min_length=1, max_length=1000)
    # No default: VM0047 does not define the slope error, so the caller picks one explicitly.
    slope_error_method: Literal["wls_residual", "provided"]
    slope_errors: SlopeErrorsIn | None = None

    @model_validator(mode="after")
    def _consistent(self):
        if (self.slope_error_method == "provided") != (self.slope_errors is not None):
            raise ValueError("slope_errors diisi bila dan hanya bila slope_error_method=provided")
        ids = [p.id for p in self.project_plots]
        if len(set(ids)) != len(ids):
            raise ValueError("id plot proyek harus unik")
        return self


class SourcedQuantity(_Strict):
    value_t_co2e: float = Field(ge=0)
    source: str = Field(min_length=10, max_length=1000)


class RemovalRequest(_Strict):
    stock_change_snapshot_id: str = Field(min_length=1, max_length=36)
    benchmark_snapshot_id: str = Field(min_length=1, max_length=36)
    leakage: SourcedQuantity  # cumulative through year t, from VMD0054
    project_emissions: SourcedQuantity
    interval_years: float = Field(gt=0, le=100)
    first_verification: bool
    previous_removal_snapshot_id: str | None = Field(default=None, max_length=36)

    @model_validator(mode="after")
    def _consistent(self):
        if self.first_verification == (self.previous_removal_snapshot_id is not None):
            raise ValueError("isi previous_removal_snapshot_id bila dan hanya bila bukan verifikasi pertama")
        return self
