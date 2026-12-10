"""Request body for the project model gate."""
from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from app.schemas.dmrv import _Strict


class ModelIdentity(_Strict):
    name: str = Field(min_length=1, max_length=255)
    version: str = Field(min_length=1, max_length=64)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PlotPrediction(_Strict):
    plot_code: str = Field(min_length=1, max_length=64)
    predicted_mg_c_per_ha: float = Field(ge=0, allow_inf_nan=False)


class GateThresholds(_Strict):
    """No defaults on purpose: no verified source fixes these limits."""

    max_abs_relative_bias: float = Field(gt=0, le=1)
    max_relative_rmse: float = Field(gt=0, le=5)
    min_plots: int = Field(ge=3, le=10_000)
    source: str = Field(min_length=20, max_length=1000)  # who set the limits and why


class ModelGateRequest(_Strict):
    model: ModelIdentity
    estimate_snapshot_id: str = Field(min_length=1, max_length=36)
    predictions: list[PlotPrediction] = Field(min_length=1, max_length=5000)
    validation_design: Literal["temporal_holdout", "spatial_holdout", "independent_site"]
    design_note: str = Field(min_length=20, max_length=2000)  # why these plots are independent of training
    thresholds: GateThresholds

    @model_validator(mode="after")
    def _unique_plots(self):
        codes = [p.plot_code for p in self.predictions]
        if len(set(codes)) != len(codes):
            raise ValueError("setiap plot hanya boleh punya satu prediksi")
        return self
