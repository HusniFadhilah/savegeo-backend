"""UAT minimal package fixes: calibration status (PK-02) and land-cover area reconciliation (DC-03/PK-05)."""
from app.services.carbon_calibration_runtime import NOT_REQUESTED_REASON, mark_calibration_not_requested
from app.services.landcover_service import LANDCOVER_AREA_TOLERANCE_PCT, landcover_area_reconciliation


def test_uncalibrated_result_states_not_applied():
    result = mark_calibration_not_requested({"model_info": {"model_name": "m"}, "area_info": {}})
    calibration = result["model_info"]["calibration"]
    assert calibration["status"] == "not_applied"
    assert calibration["reason"] == NOT_REQUESTED_REASON
    assert result["model_info"]["model_name"] == "m"


def test_existing_calibration_status_is_kept():
    original = {"model_info": {"calibration": {"status": "applied", "model_id": 4}}}
    assert mark_calibration_not_requested(original) is original


def test_result_without_model_info_gets_status():
    assert mark_calibration_not_requested({})["model_info"]["calibration"]["status"] == "not_applied"


def test_area_reconciliation_within_tolerance():
    # 489 ha AOI, 485 ha classified -> 0.8 % unclassified
    summary = landcover_area_reconciliation(4_890_000, 485.0)
    assert summary["aoi_area_ha"] == 489.0
    assert summary["unclassified_area_ha"] == 4.0
    assert summary["unclassified_area_pct"] == 0.8
    assert summary["area_tolerance_pct"] == LANDCOVER_AREA_TOLERANCE_PCT == 2.0
    assert summary["area_within_tolerance"] is True
    assert summary["percentage_basis"] == "classified_area"


def test_area_reconciliation_outside_tolerance():
    summary = landcover_area_reconciliation(4_890_000, 450.0)
    assert summary["unclassified_area_pct"] == 8.0
    assert summary["area_within_tolerance"] is False


def test_area_reconciliation_classified_larger_than_aoi_is_signed():
    summary = landcover_area_reconciliation(1_000_000, 101.0)
    assert summary["unclassified_area_ha"] == -1.0
    assert summary["area_within_tolerance"] is True


def test_area_reconciliation_ignores_empty_aoi():
    assert landcover_area_reconciliation(0, 10.0) == {}
