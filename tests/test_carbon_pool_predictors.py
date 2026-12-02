from unittest.mock import MagicMock, patch

from app.services import carbon_pool_service


def test_2010_predictors_merge_landsat7_to_cover_landsat5_acquisition_gaps():
    with patch.object(carbon_pool_service, "ee") as ee:
        carbon_pool_service._landsat_predictors(MagicMock(), 2010)
        requested = [call.args[0] for call in ee.ImageCollection.call_args_list]
        assert "LANDSAT/LT05/C02/T1_L2" in requested
        assert "LANDSAT/LE07/C02/T1_L2" in requested
        ee.ImageCollection.return_value.merge.assert_called_once()
        ee.ImageCollection.return_value.merge.return_value.filterBounds.return_value.filterDate.assert_called_once_with("2010-01-01", "2011-01-01")


def test_gedi_l4a_training_uses_native_footprint_scale():
    gedi_l4a_dataset = "_".join(("GEDI", "L4A", "MONTHLY"))
    assert carbon_pool_service._training_sample_scale({"key": gedi_l4a_dataset, "resolution": 25}) == 25
    assert carbon_pool_service._training_sample_scale({"key": "GEDI_L4D", "resolution": 30}) == 300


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
