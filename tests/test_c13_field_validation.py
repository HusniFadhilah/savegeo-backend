from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
from pyproj import Transformer

from scripts.evaluate_c13_field_validation import (
    error_metrics,
    failure_qualification,
    fit_bias_offset,
    inside_training_region,
    leave_one_location_out_recalibration,
    leave_one_plot_out_bias_offset,
    load_bu_dessy,
    load_dahana,
    metrics_by_location,
    _predict_plot_means,
    square_plot_bounds,
)
from scripts.prepare_bu_dessy_validation import build as build_bu_dessy_validation


def _write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join([",".join(header), *[",".join(map(str, row)) for row in rows]]) + "\n", encoding="utf-8")


def test_bu_dessy_package_keeps_one_measurement_per_place(tmp_path):
    package = tmp_path / "package"
    _write_csv(package / "Koordinat_Lengkap_Dikoreksi.csv", ["Point ID", "Latitude", "Longitude"], [
        (1, -7.05, 110.44), (2, -7.05, 110.44),   # same place, 2024 and 2026 -> keep 2024
        (3, -6.60, 110.60), (4, -6.60, 110.60),   # one coordinate, two location labels -> drop both
        (5, -7.10, 110.20), (6, -7.10, 110.20),   # same place twice in 2026 -> ambiguous, drop
        (7, -6.75, 111.37),                       # unique
    ])                                            # 8 has no coordinate -> drop
    _write_csv(package / "outputs_notebook" / "plot_level_dataset.csv", ["Point ID", "location", "transect", "year"], [
        (1, "tembalang", "T1", 2024), (2, "tembalang", "T1", 2026), (3, "jepara", "T1", 2026),
        (4, "pleburan", "T1", 2026), (5, "khdtk", "T1", 2026), (6, "khdtk", "T2", 2026),
        (7, "rembang", "T1", 2024), (8, "batang", "T1", 2024),
    ])
    _write_csv(package / "Data_Pohon_Lengkap.csv", ["Point ID", "Biomassa (kg)"], [
        (1, 100.0), (1, ""), (2, 90.0), (3, 10.0), (4, 10.0), (5, 5.0), (6, 6.0), (7, 40.0), (8, 1.0),
    ])

    rows, summary = build_bu_dessy_validation(package)

    assert sorted({row["Point ID"] for row in rows}) == ["1", "7"]
    assert all(row["Luas Plot (m2)"] == 400 for row in rows)
    assert summary["tree_rows_without_biomass_dropped"] == {"1": 1}
    assert summary["excluded"]["2"].startswith("repeat measurement of plot 1")
    assert summary["excluded"]["3"].startswith("coordinate shared by different locations")
    assert summary["excluded"]["5"].startswith("same location measured twice")
    assert summary["excluded"]["8"] == "no corrected coordinate"

    output = tmp_path / "validation.csv"
    _write_csv(output, list(rows[0]), [tuple(row.values()) for row in rows])
    plots = load_bu_dessy(output)
    assert [(plot["plot_id"], plot["location"]) for plot in plots] == [("1", "tembalang"), ("7", "rembang")]
    assert plots[0]["observed_mg_c_ha"] == pytest.approx(100.0 * 0.47 * 10 / 400)


def test_single_plot_fixture_gets_a_per_plot_location():
    plots = load_bu_dessy(Path("tests/fixtures/dmrv/bu_dessy_sample.csv"))

    assert plots[0]["location"] == "plot-1"


def test_training_region_membership_uses_the_model_bounding_box():
    region = {"type": "bbox", "min_lon": 110.0, "min_lat": -8.0, "max_lon": 111.0, "max_lat": -7.0}

    assert inside_training_region({"longitude": 110.44, "latitude": -7.05}, region) is True
    assert inside_training_region({"longitude": 111.37, "latitude": -6.75}, region) is False
    assert inside_training_region({"longitude": 110.44, "latitude": -7.05}, {}) is None


def test_recalibration_never_uses_the_held_out_location():
    plots = [
        {"location": "a", "observed_mg_c_ha": 20.0, "prediction_mg_c_ha": 10.0},
        {"location": "a", "observed_mg_c_ha": 40.0, "prediction_mg_c_ha": 20.0},
        {"location": "b", "observed_mg_c_ha": 60.0, "prediction_mg_c_ha": 30.0},
        {"location": "c", "observed_mg_c_ha": 80.0, "prediction_mg_c_ha": 40.0},
        {"location": "c", "observed_mg_c_ha": 999.0, "prediction_mg_c_ha": None},
    ]

    result = leave_one_location_out_recalibration(plots)

    assert result["status"] == "computed"
    assert result["n_plots"] == 4
    assert result["n_locations"] == 3
    # observed = 2 x predicted everywhere, so each held-out location is recovered exactly
    assert result["rmse_mg_c_ha"] == pytest.approx(0.0, abs=1e-9)
    assert result["baseline_metrics"]["bias_mg_c_ha"] == pytest.approx(-25.0)
    assert [fold["location"] for fold in result["folds"]] == ["a", "b", "c"]
    assert all(fold["slope"] == pytest.approx(2.0) for fold in result["folds"])
    assert leave_one_location_out_recalibration(plots[:2])["status"] == "not_computed"


def test_metrics_by_location_skip_plots_without_prediction():
    plots = [
        {"location": "a", "observed_mg_c_ha": 20.0, "prediction_mg_c_ha": 10.0},
        {"location": "b", "observed_mg_c_ha": 60.0, "prediction_mg_c_ha": None},
    ]

    assert list(metrics_by_location(plots)) == ["a"]
    assert metrics_by_location(plots)["a"]["bias_mg_c_ha"] == pytest.approx(-10.0)


def test_approved_field_fixtures_aggregate_dry_biomass_to_plot_carbon_density():
    dahana = load_dahana(Path("app/data/dmrv/pt_dahana_subang_field_inventory.csv"))
    bu_dessy = load_bu_dessy(Path("tests/fixtures/dmrv/bu_dessy_sample.csv"))

    assert len(dahana) == 10
    assert sum(plot["tree_count"] for plot in dahana) == 90
    assert len(bu_dessy) == 1
    assert bu_dessy[0]["tree_count"] == 21
    assert bu_dessy[0]["plot_area_m2"] == 400
    assert bu_dessy[0]["survey_year"] == 2024
    assert bu_dessy[0]["observed_mg_c_ha"] == pytest.approx(111.75093, abs=1e-5)


def test_square_plot_proxy_uses_confirmed_area_and_utm_metric_dimensions():
    bounds = square_plot_bounds(110.4396388889, -7.0527222222, 400)
    forward = Transformer.from_crs("EPSG:4326", "EPSG:32749", always_xy=True)
    west, south = forward.transform(bounds["west"], bounds["south"])
    east, north = forward.transform(bounds["east"], bounds["north"])

    assert east - west == pytest.approx(20, abs=0.01)
    assert north - south == pytest.approx(20, abs=0.01)


def test_bias_offset_uses_only_plots_with_model_predictions():
    calibration = [
        {"observed_mg_c_ha": 15.0, "prediction_mg_c_ha": 10.0},
        {"observed_mg_c_ha": 21.0, "prediction_mg_c_ha": 20.0},
        {"observed_mg_c_ha": 31.0, "prediction_mg_c_ha": 30.0},
        {"observed_mg_c_ha": 90.0, "prediction_mg_c_ha": None},
    ]

    assert fit_bias_offset(calibration) == pytest.approx(7 / 3)
    with pytest.raises(ValueError, match="At least three"):
        fit_bias_offset(calibration[:2])


def test_lopo_offset_uses_only_the_other_plots_for_each_fold():
    plots = [
        {"plot_id": "a", "observed_mg_c_ha": 12.0, "prediction_mg_c_ha": 10.0},
        {"plot_id": "b", "observed_mg_c_ha": 23.0, "prediction_mg_c_ha": 20.0},
        {"plot_id": "c", "observed_mg_c_ha": 32.0, "prediction_mg_c_ha": 30.0},
        {"plot_id": "d", "observed_mg_c_ha": 41.0, "prediction_mg_c_ha": 40.0},
    ]

    result = leave_one_plot_out_bias_offset(plots)

    assert result["status"] == "computed"
    assert result["n_plots"] == 4
    assert result["validation_method"] == "leave_one_plot_out_within_dahana_calibration_site"
    assert result["plot_results"][0]["plot_id"] == "a"
    assert result["plot_results"][0]["training_offset_mg_c_ha"] == pytest.approx(2.0)
    assert result["baseline_metrics"]["n_plots"] == 4
    assert result["rmse_improvement_mg_c_ha"] > 0


def test_single_independent_plot_metrics_are_labeled_preliminary():
    result = error_metrics([111.75], [120.0])

    assert result["n_plots"] == 1
    assert result["bias_mg_c_ha"] == pytest.approx(8.25)
    assert result["rmse_mg_c_ha"] == pytest.approx(8.25)
    assert result["mae_mg_c_ha"] == pytest.approx(8.25)
    assert result["r2"] is None
    assert result["pearson_r"] is None
    assert result["median_absolute_error_mg_c_ha"] == pytest.approx(8.25)
    assert result["qualification"] == "single_plot_preliminary_not_generalizable"


def test_c13_unavailable_provider_is_not_mislabeled_as_missing_model():
    transport_error = type("TransportError", (Exception,), {})("offline")

    assert failure_qualification(transport_error) == "not_computed_provider_transport_failure"
    assert failure_qualification(ValueError("invalid model")) == "not_computed_model_or_inference_failure"


def test_field_predictions_are_requested_per_plot_not_one_large_bounding_box(monkeypatch):
    calls = []
    sampling_crs = []

    class Geometry:
        @staticmethod
        def Polygon(coordinates, **_kwargs):
            return SimpleNamespace(coordinates=coordinates, bounds=lambda **kwargs: ("bounds", coordinates))

    class FeatureCollection:
        def __init__(self, features):
            self.features = features

    class Reducer:
        @staticmethod
        def mean():
            return SimpleNamespace(combine=lambda *_args, **_kwargs: "mean+count")

        @staticmethod
        def count():
            return "count"

    class FakeImage:
        def reduceRegions(self, *, collection, crs, **_kwargs):
            assert len(collection.features) == 1
            sampling_crs.append(crs)
            feature = collection.features[0]
            self.plot_id = feature[1]["plot_id"]
            return self

        def getInfo(self):
            return {"features": [{"properties": {
                "plot_id": self.plot_id,
                "carbon_estimated_mean": 25.5,
                "carbon_estimated_count": 1,
            }}]}

    ee = SimpleNamespace(
        Geometry=Geometry,
        Feature=lambda geometry, properties: (geometry, properties),
        FeatureCollection=FeatureCollection,
        Reducer=Reducer,
    )
    monkeypatch.setitem(sys.modules, "ee", ee)

    class Engine:
        last_s2_image_count = None

        def predict_for_region(self, **kwargs):
            calls.append(kwargs["roi"])
            self.last_s2_image_count = 3
            return FakeImage()

    predictions, image_count, pixel_counts = _predict_plot_means(
        Engine(),
        [
            {"plot_id": "near", "longitude": 110.4, "latitude": -7.0, "plot_area_m2": 400},
            {"plot_id": "far", "longitude": 120.4, "latitude": -3.0, "plot_area_m2": 400},
        ],
        2024,
    )

    assert len(calls) == 2
    assert calls[0] != calls[1]
    assert sampling_crs == ["EPSG:32749", "EPSG:32751"]
    assert predictions == {"near": 25.5, "far": 25.5}
    assert image_count == 3
    assert pixel_counts == {"near": 1, "far": 1}
