from unittest.mock import MagicMock, patch

from app.services import carbon_pool_service
from app.services.gee_common import AnalysisError


def test_2010_predictors_merge_landsat7_to_cover_landsat5_acquisition_gaps():
    with patch.object(carbon_pool_service, "ee") as ee:
        carbon_pool_service._landsat_predictors(MagicMock(), 2010)
        requested = [call.args[0] for call in ee.ImageCollection.call_args_list]
        assert "LANDSAT/LT05/C02/T1_L2" in requested
        assert "LANDSAT/LE07/C02/T1_L2" in requested
        ee.ImageCollection.return_value.merge.assert_called_once()
        ee.ImageCollection.return_value.merge.return_value.filterBounds.return_value.filterDate.assert_called_once_with("2010-01-01", "2011-01-01")


def test_gedi_l4a_training_uses_native_footprint_scale():
    assert carbon_pool_service._training_sample_scale({
        "gee_id": "LARSE/GEDI/GEDI04_A_002_MONTHLY", "resolution": 25,
    }) == 25
    assert carbon_pool_service._training_sample_scale({"gee_id": "LARSE/GEDI/GEDI04_D_002", "resolution": 30}) == 300


def test_gedi_l4a_samples_valid_footprints_instead_of_random_area():
    reference, predictors, block, region = (MagicMock() for _ in range(4))
    with patch.object(carbon_pool_service, "ee"):
        result = carbon_pool_service._sample_training_reference(
            reference, predictors, block, region, 25, 1600,
            {"gee_id": "LARSE/GEDI/GEDI04_A_002_MONTHLY"},
        )
    stack = reference.addBands.return_value.addBands.return_value
    stratified = stack.addBands.return_value.stratifiedSample
    stratified.assert_called_once_with(
        numPoints=1600, classBand="sampling_class", region=region, scale=25,
        seed=42, geometries=False, tileScale=4, dropNulls=True,
    )
    assert result is stratified.return_value
    stack.sample.assert_not_called()


def test_other_references_keep_random_sampling():
    reference, predictors, block, region = (MagicMock() for _ in range(4))
    carbon_pool_service._sample_training_reference(
        reference, predictors, block, region, 300, 1600, {"gee_id": "other"},
    )
    stack = reference.addBands.return_value.addBands.return_value
    stack.sample.assert_called_once_with(
        region=region, scale=300, numPixels=1600, seed=42, geometries=False, tileScale=4,
    )
    stack.addBands.assert_not_called()


def test_agb_rf_supports_large_aoi_while_other_regional_rf_limits_remain():
    assert not carbon_pool_service._rf_large_aoi_is_restricted(
        200_000, allow_large=False, target_pool="aboveground_biomass_carbon"
    )
    assert carbon_pool_service._rf_large_aoi_is_restricted(
        200_000, allow_large=False, target_pool="soil_organic_carbon"
    )
    assert not carbon_pool_service._rf_large_aoi_is_restricted(
        200_000, allow_large=True, target_pool="soil_organic_carbon"
    )


def test_agb_prediction_is_not_masked_to_sparse_reference_footprints():
    predicted = MagicMock()

    result = carbon_pool_service._mask_pool_prediction(
        predicted, is_detritus=False, roi=MagicMock(), analysis_year=2026
    )

    assert result is predicted
    predicted.updateMask.assert_not_called()


def test_detritus_prediction_keeps_its_tree_cover_mask():
    predicted = MagicMock()
    roi = MagicMock()
    mask = MagicMock()

    with patch.object(carbon_pool_service, "_detritus_prediction_mask", return_value=mask):
        result = carbon_pool_service._mask_pool_prediction(
            predicted, is_detritus=True, roi=roi, analysis_year=2026
        )

    predicted.updateMask.assert_called_once_with(mask)
    assert result is predicted.updateMask.return_value


def test_sparse_detritus_fit_uses_reference_proxy_for_export_only():
    reference = MagicMock(name="proxy_reference")
    model = {"name": "pool_rf_tropical_litter_reference", "metadata_json": {
        "compatible_reference_datasets": ["TROPICAL_LITTER_REFERENCE"],
    }}
    shortage = AnalysisError("too few samples", 422, extra={
        "code": "insufficient_reference_training_samples",
    })

    with patch.object(carbon_pool_service, "get_dataset_meta", return_value={"resolution": 300}), \
            patch.object(carbon_pool_service, "load_carbon_reference_ee", return_value=reference), \
            patch.object(carbon_pool_service, "get_builtin_carbon_model", return_value=model), \
            patch.object(carbon_pool_service, "_random_forest", side_effect=shortage):
        result = carbon_pool_service.build_pool_export_image(
            MagicMock(), {
                "reference_dataset": "TROPICAL_LITTER_REFERENCE",
                "dataset_year": 2010,
                "model_name": model["name"],
                "year": 2026,
            },
            MagicMock(),
        )

    assert result is reference


def test_sparse_detritus_fallback_does_not_hide_other_training_errors():
    shortage = AnalysisError("too few samples", 422, extra={
        "code": "insufficient_reference_training_samples",
    })
    assert carbon_pool_service._can_use_detritus_reference_fallback(
        "TROPICAL_LITTER_REFERENCE", shortage
    )
    assert carbon_pool_service._can_use_detritus_reference_fallback(
        "TROPICAL_DEADWOOD_REFERENCE", shortage
    )
    assert not carbon_pool_service._can_use_detritus_reference_fallback("GEDI_L4A", shortage)
    assert not carbon_pool_service._can_use_detritus_reference_fallback(
        "TROPICAL_LITTER_REFERENCE", AnalysisError("GEE unavailable", 503)
    )
