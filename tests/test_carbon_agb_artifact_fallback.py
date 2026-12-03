from copy import deepcopy
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services import carbon_pool_service as service
from app.services.gee_common import AnalysisError


@pytest.mark.parametrize(
    "fit_error,expected_mode",
    [
        (None, "model"),
        (
            AnalysisError("too few samples", 422, extra={"code": "insufficient_reference_training_samples"}),
            "reference_only",
        ),
    ],
)
def test_missing_saved_agb_artifact_falls_back_without_failing(fit_error, expected_mode):
    saved_model = {
        "name": "reference_gedi_l4a",
        "version": "1",
        "algorithm": "Random Forest",
        "description": "saved model",
        "metadata_json": {
            "method": "saved_reference_ensemble",
            "compatible_reference_datasets": ["GEDI_L4A_MONTHLY"],
        },
    }
    fallback_model = {
        "name": "pool_rf_gedi_l4a_monthly",
        "version": "1.0",
        "algorithm": "Random Forest",
        "description": "AOI reference RF",
        "metadata_json": {
            "method": "reference_raster",
            "compatible_reference_datasets": ["GEDI_L4A_MONTHLY"],
            "target_pool": "aboveground_biomass_carbon",
        },
    }
    meta = {
        "name": "GEDI L4A Monthly",
        "full_name": "GEDI L4A Monthly",
        "year": 2020,
        "selection_year": 2020,
        "resolution": 25,
        "unit": "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "description": "GEDI L4A source raster",
        "gee_id": "LARSE/GEDI/GEDI04_A_002_MONTHLY",
    }
    raw = {
        "agb_mean": 40,
        "agb_stdDev": 8,
        "agb_min": 5,
        "agb_max": 90,
        "agb_p2": 8,
        "agb_p5": 12,
        "agb_p25": 30,
        "agb_p50": 40,
        "agb_p75": 50,
        "agb_p95": 75,
        "agb_p98": 85,
        "agb_histogram": {"bucketMeans": [20, 40, 60], "histogram": [2, 5, 3]},
        "valid_area_sum": 80,
        "aoi_area": 100,
        "carbon_total_sum": 3200,
    }
    roi = MagicMock()
    roi.bounds.return_value = roi
    roi.area.return_value.getInfo.return_value = 100_000
    reference = MagicMock(name="GEDI reference")
    reference.clip.return_value = reference
    reference.addBands.return_value = reference
    reference.reduceRegion.return_value.set.return_value.getInfo.return_value = raw
    reference.getMapId.return_value = {"tile_fetcher": SimpleNamespace(url_format="reference/{z}/{x}/{y}")}
    predicted = MagicMock(name="AOI RF result")
    predicted.clip.return_value = predicted
    predicted.addBands.return_value = predicted
    predicted.getMapId.return_value = {"tile_fetcher": SimpleNamespace(url_format="predicted/{z}/{x}/{y}")}
    predicted.reduceRegion.return_value.set.return_value.getInfo.return_value = raw
    defaults = {
        "max_pixels": 1_000_000,
        "carbon_vis_min": 0,
        "carbon_vis_max": 200,
        "carbon_vis_palette": ["000000", "ffff00"],
        "carbon_co2_factor": 3.67,
        "carbon_pool_map_resolution_m": {"agb": 30},
        "carbon_pool_visualization": {},
    }

    with (
        patch.object(service, "ee") as ee,
        patch.object(service, "_geometry", return_value=roi),
        patch.object(service, "get_dataset_meta", return_value=deepcopy(meta)),
        patch.object(service, "load_carbon_reference_ee", return_value=reference),
        patch.object(service, "get_builtin_carbon_model", side_effect=[saved_model, fallback_model]),
        patch.object(
            service, "_random_forest", side_effect=fit_error or ((predicted, {"n_samples": 100}),)
        ) as fit,
        patch.object(service, "apply_carbon_map_grid", side_effect=lambda image, _resolution: image),
        patch.object(service.config_service, "get_analysis_defaults", return_value=defaults),
        patch(
            "app.services.carbon_saved_models.saved_model_image",
            side_effect=AnalysisError(
                "artifact missing",
                503,
                extra={"code": "saved_model_artifact_unavailable"},
            ),
        ),
        patch(
            "app.services.carbon_annual_store.estimate_identity",
            return_value=("annual-key", {}, date(2026, 12, 3)),
        ),
        patch("app.services.carbon_annual_store.load_summary", return_value=None),
        patch("app.services.carbon_annual_store.save_summary", return_value=True),
    ):
        result = service.analyze_carbon_pool(
            MagicMock(),
            {
                "aoi": {"west": 110, "south": -3, "east": 111, "north": -2},
                "year": 2026,
                "dataset_year": 2020,
                "reference_dataset": "GEDI_L4A_MONTHLY",
                "model_name": saved_model["name"],
                "clip_to_aoi": True,
            },
        )

    assert result["model_info"]["display_mode"] == expected_mode
    assert "Artefak model tersimpan tidak tersedia" in result["model_info"]["method_description"]
    if expected_mode == "model":
        assert result["model_info"]["model_name"] == fallback_model["name"]
        assert result["model_info"]["model_fallback"] == "aoi_reference_rf"
        assert result["carbon_estimated"]["tile_url"] == "predicted/{z}/{x}/{y}"
        fit.assert_called_once()
    else:
        assert result["model_info"]["model_name"] == "reference_only"
        assert result["model_info"]["model_fallback"] == "reference_raster"
        assert "bukan estimasi tahunan" in result["model_info"]["method_description"]
        assert result["carbon_estimated"]["tile_url"] is None
        assert result["carbon_reference"]["tile_url"] == "reference/{z}/{x}/{y}"
        fit.assert_called_once()
    ee.Image.pixelArea.assert_called_once()
