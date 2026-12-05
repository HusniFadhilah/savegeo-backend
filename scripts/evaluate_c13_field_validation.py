"""Evaluate a SaveGeo carbon model with Dahana calibration and Bu Dessy holdout.

Predictions use the stored SaveGeo GEDI/Sentinel-2 model through the existing
CarbonInferenceEngine and Earth Engine. No catalog or database state is changed.

``--bu-dessy-csv`` takes either the one-plot test fixture or the multi-plot file
built by ``scripts.prepare_bu_dessy_validation`` from the partner package. With
several plots the report adds metrics per location, separately for plots inside
and outside the model's training region, and a leave-one-location-out linear
recalibration that shows whether field data from other places improve a place
the correction never saw.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pyproj import Transformer

CARBON_FRACTION = 0.47
MODEL_NAME = "gedi_l4d_ridge_s2_dem_lc_2023"
MODEL_VERSION = "gedi-l4d-2023"
MODEL_SCALE_M = 30
MODEL_CLOUD_THRESHOLD = 70


def _finite_number(value: str, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _plot_summary(rows: list[dict[str, str]], *, dataset: str, plot_key: str,
                  year_key: str, area_key: str, biomass_key: str,
                  latitude_key: str, longitude_key: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        plot_id = str(row.get(plot_key, "")).strip()
        if not plot_id:
            raise ValueError(f"{dataset}: plot identifier is missing")
        grouped[plot_id].append(row)

    plots = []
    for plot_id, tree_rows in sorted(grouped.items(), key=lambda item: item[0]):
        areas = {_finite_number(row.get(area_key), area_key) for row in tree_rows}
        years = {int(_finite_number(row.get(year_key), year_key)) for row in tree_rows}
        latitudes = {_finite_number(row.get(latitude_key), latitude_key) for row in tree_rows}
        longitudes = {_finite_number(row.get(longitude_key), longitude_key) for row in tree_rows}
        if len(areas) != 1 or len(years) != 1 or len(latitudes) != 1 or len(longitudes) != 1:
            raise ValueError(f"{dataset} plot {plot_id}: area, year, and coordinates must be consistent")
        area_m2 = areas.pop()
        latitude = latitudes.pop()
        longitude = longitudes.pop()
        year = years.pop()
        if area_m2 <= 0 or area_m2 > 4_000_000 or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise ValueError(f"{dataset} plot {plot_id}: area or coordinates are out of range")
        dry_biomass_kg = sum(_finite_number(row.get(biomass_key), biomass_key) for row in tree_rows)
        if dry_biomass_kg < 0:
            raise ValueError(f"{dataset} plot {plot_id}: biomass cannot be negative")
        observed_mg_c_ha = dry_biomass_kg * CARBON_FRACTION * 10 / area_m2
        plots.append({
            "dataset": dataset,
            "plot_id": plot_id,
            "survey_year": year,
            "plot_area_m2": area_m2,
            "latitude": latitude,
            "longitude": longitude,
            "tree_count": len(tree_rows),
            "dry_aboveground_biomass_kg": dry_biomass_kg,
            "observed_mg_c_ha": observed_mg_c_ha,
        })
    return plots


def load_dahana(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return _plot_summary(
            list(csv.DictReader(stream)), dataset="PT Dahana calibration",
            plot_key="plot_code", year_key="survey_year", area_key="plot_area_m2",
            biomass_key="biomass_kg", latitude_key="latitude", longitude_key="longitude",
        )


def load_bu_dessy(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    plots = _plot_summary(
        rows, dataset="Bu Dessy independent validation",
        plot_key="Point ID", year_key="Tahun", area_key="Luas Plot (m2)",
        biomass_key="Biomassa (kg)", latitude_key="Latitude", longitude_key="Longitude",
    )
    # The single-plot fixture has no location column; the multi-plot file from
    # scripts.prepare_bu_dessy_validation does. Location keeps a place's plots together
    # in the leave-one-location-out check.
    labels = {str(row.get("Point ID", "")).strip(): str(row.get("Lokasi") or "").strip().lower() for row in rows}
    for plot in plots:
        plot["location"] = labels.get(plot["plot_id"]) or f"plot-{plot['plot_id']}"
    return plots


def local_utm_epsg(longitude: float, latitude: float) -> int:
    """Return the metric UTM CRS used for plot construction and raster sampling."""
    if not -80 <= latitude <= 84:
        raise ValueError("Plot latitude is outside the UTM latitude range")
    zone = min(60, max(1, int((longitude + 180) // 6) + 1))
    return (32700 if latitude < 0 else 32600) + zone


def square_plot_bounds(longitude: float, latitude: float, area_m2: float) -> dict[str, float]:
    """Build the confirmed square-area proxy in local UTM coordinates."""
    epsg = local_utm_epsg(longitude, latitude)
    forward = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    reverse = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    x, y = forward.transform(longitude, latitude)
    half = math.sqrt(area_m2) / 2
    corners = [reverse.transform(x - half, y - half), reverse.transform(x + half, y + half)]
    west, south = corners[0]
    east, north = corners[1]
    return {"west": west, "south": south, "east": east, "north": north}


def fit_bias_offset(calibration: list[dict[str, Any]]) -> float:
    pairs = [row for row in calibration if row.get("prediction_mg_c_ha") is not None]
    if len(pairs) < 3:
        raise ValueError("At least three valid Dahana plot predictions are required for calibration")
    residuals = [float(row["observed_mg_c_ha"]) - float(row["prediction_mg_c_ha"]) for row in pairs]
    return sum(residuals) / len(residuals)


def leave_one_plot_out_bias_offset(calibration: list[dict[str, Any]]) -> dict[str, Any]:
    """Evaluate the additive correction without fitting it to each held-out plot."""
    rows = [
        row for row in calibration
        if row.get("prediction_mg_c_ha") is not None
        and math.isfinite(float(row["prediction_mg_c_ha"]))
        and math.isfinite(float(row["observed_mg_c_ha"]))
    ]
    if len(rows) < 4:
        return {
            "status": "not_computed",
            "reason": "LOPO offset evaluation requires at least four predicted calibration plots",
            "n_plots": len(rows),
        }
    observed: list[float] = []
    predicted: list[float] = []
    baseline: list[float] = []
    fold_rows: list[dict[str, Any]] = []
    for index, held_out in enumerate(rows):
        training = [row for train_index, row in enumerate(rows) if train_index != index]
        offset = fit_bias_offset(training)
        raw_prediction = float(held_out["prediction_mg_c_ha"])
        corrected = max(0.0, raw_prediction + offset)
        actual = float(held_out["observed_mg_c_ha"])
        observed.append(actual)
        predicted.append(corrected)
        baseline.append(raw_prediction)
        fold_rows.append({
            "plot_id": str(held_out["plot_id"]),
            "observed_mg_c_ha": actual,
            "baseline_prediction_mg_c_ha": raw_prediction,
            "prediction_mg_c_ha": corrected,
            "training_offset_mg_c_ha": offset,
        })
    adjusted_metrics = error_metrics(observed, predicted)
    baseline_metrics = error_metrics(observed, baseline)
    return {
        "status": "computed",
        **adjusted_metrics,
        "baseline_metrics": baseline_metrics,
        "rmse_improvement_mg_c_ha": baseline_metrics["rmse_mg_c_ha"] - adjusted_metrics["rmse_mg_c_ha"],
        "mae_improvement_mg_c_ha": baseline_metrics["mae_mg_c_ha"] - adjusted_metrics["mae_mg_c_ha"],
        "validation_method": "leave_one_plot_out_within_dahana_calibration_site",
        "scope_note": "This internal site-level check does not establish transfer to another region or independent model accuracy.",
        "plot_results": fold_rows,
    }


def error_metrics(observed: list[float], predicted: list[float]) -> dict[str, Any]:
    if not observed or len(observed) != len(predicted):
        raise ValueError("Observed and predicted values must be non-empty and aligned")
    errors = [p - o for o, p in zip(observed, predicted, strict=True)]
    return {
        "n_plots": len(errors),
        "bias_mg_c_ha": sum(errors) / len(errors),
        "rmse_mg_c_ha": math.sqrt(sum(error * error for error in errors) / len(errors)),
        "mae_mg_c_ha": sum(abs(error) for error in errors) / len(errors),
        "median_absolute_error_mg_c_ha": _median([abs(error) for error in errors]),
        "r2": None if len(errors) < 2 else _r2(observed, predicted),
        "pearson_r": None if len(errors) < 3 else _pearson(observed, predicted),
        "qualification": "single_plot_preliminary_not_generalizable" if len(errors) == 1 else "preliminary",
    }


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def _pearson(observed: list[float], predicted: list[float]) -> float | None:
    n = len(observed)
    mean_o, mean_p = sum(observed) / n, sum(predicted) / n
    so = math.sqrt(sum((o - mean_o) ** 2 for o in observed))
    sp = math.sqrt(sum((p - mean_p) ** 2 for p in predicted))
    if so <= 0 or sp <= 0:
        return None
    return sum((o - mean_o) * (p - mean_p) for o, p in zip(observed, predicted, strict=True)) / (so * sp)


def _fit_linear(pairs: list[tuple[float, float]]) -> tuple[float, float]:
    """Least-squares ``observed = intercept + slope * predicted``."""
    n = len(pairs)
    mean_p = sum(p for p, _ in pairs) / n
    mean_o = sum(o for _, o in pairs) / n
    spread = sum((p - mean_p) ** 2 for p, _ in pairs)
    slope = 0.0 if spread <= 0 else sum((p - mean_p) * (o - mean_o) for p, o in pairs) / spread
    return mean_o - slope * mean_p, slope


def leave_one_location_out_recalibration(plots: list[dict[str, Any]]) -> dict[str, Any]:
    """Refit a linear correction on the other locations and score each held-out location.

    This tests whether field data from some places improve the model at a place the
    correction never saw. Plots of one location are always held out together.
    """
    rows = [plot for plot in plots if plot.get("prediction_mg_c_ha") is not None]
    locations = sorted({str(plot["location"]) for plot in rows})
    if len(locations) < 3:
        return {"status": "not_computed", "reason": "needs plots from at least three locations",
                "n_locations": len(locations)}
    observed, corrected, raw, folds = [], [], [], []
    for location in locations:
        training = [(float(p["prediction_mg_c_ha"]), float(p["observed_mg_c_ha"]))
                    for p in rows if str(p["location"]) != location]
        intercept, slope = _fit_linear(training)
        held_out = [p for p in rows if str(p["location"]) == location]
        for plot in held_out:
            prediction = float(plot["prediction_mg_c_ha"])
            observed.append(float(plot["observed_mg_c_ha"]))
            raw.append(prediction)
            corrected.append(max(0.0, intercept + slope * prediction))
        folds.append({"location": location, "n_plots": len(held_out),
                      "intercept_mg_c_ha": intercept, "slope": slope})
    adjusted = error_metrics(observed, corrected)
    baseline = error_metrics(observed, raw)
    return {
        "status": "computed",
        "method": "linear recalibration observed = a + b * predicted, leave one location out",
        **adjusted,
        "baseline_metrics": baseline,
        "rmse_improvement_mg_c_ha": baseline["rmse_mg_c_ha"] - adjusted["rmse_mg_c_ha"],
        "n_locations": len(locations),
        "folds": folds,
    }


def inside_training_region(plot: dict[str, Any], region: dict[str, Any]) -> bool | None:
    """Whether a plot lies in the model's training bounding box (None when unknown)."""
    if region.get("type") != "bbox":
        return None
    return (float(region["min_lon"]) <= float(plot["longitude"]) <= float(region["max_lon"])
            and float(region["min_lat"]) <= float(plot["latitude"]) <= float(region["max_lat"]))


def metrics_by_location(plots: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for plot in plots:
        if plot.get("prediction_mg_c_ha") is not None:
            grouped[str(plot["location"])].append(plot)
    return {
        location: error_metrics([float(p["observed_mg_c_ha"]) for p in members],
                                [float(p["prediction_mg_c_ha"]) for p in members])
        for location, members in sorted(grouped.items())
    }


def failure_qualification(exc: Exception) -> str:
    """Classify an incomplete run without implying the model was unavailable."""
    if type(exc).__name__ in {"TransportError", "Timeout", "ConnectionError"}:
        return "not_computed_provider_transport_failure"
    if isinstance(exc, ValueError):
        return "not_computed_model_or_inference_failure"
    return "not_computed_evaluation_failure"


def _r2(observed: list[float], predicted: list[float]) -> float | None:
    mean = sum(observed) / len(observed)
    denominator = sum((value - mean) ** 2 for value in observed)
    if denominator <= 0:
        return None
    return 1 - sum((actual - guess) ** 2 for actual, guess in zip(observed, predicted, strict=True)) / denominator


def _square_plot_coordinates(longitude: float, latitude: float, area_m2: float) -> list[list[float]]:
    """Return a true metric square transformed from local UTM to lon/lat."""
    epsg = local_utm_epsg(longitude, latitude)
    forward = Transformer.from_crs("EPSG:4326", f"EPSG:{epsg}", always_xy=True)
    reverse = Transformer.from_crs(f"EPSG:{epsg}", "EPSG:4326", always_xy=True)
    x, y = forward.transform(longitude, latitude)
    half = math.sqrt(area_m2) / 2
    return [
        list(reverse.transform(x - half, y - half)),
        list(reverse.transform(x + half, y - half)),
        list(reverse.transform(x + half, y + half)),
        list(reverse.transform(x - half, y + half)),
        list(reverse.transform(x - half, y - half)),
    ]


def _predict_plot_means(
    engine, plots: list[dict[str, Any]], year: int,
) -> tuple[dict[str, float], int | None, dict[str, int]]:
    """Reduce SaveGeo's predicted raster over each exact plot footprint.

    Keep the inference request to one plot at a time. A single bounding box for
    a set of field plots can span a large area with no samples and exceed Earth
    Engine's native processing budget before zonal reduction begins.
    """
    import ee

    predictions, pixel_counts, image_counts = {}, {}, []
    reducer = ee.Reducer.mean().combine(
        ee.Reducer.count(), sharedInputs=True,
    )
    for plot in plots:
        longitude, latitude = float(plot["longitude"]), float(plot["latitude"])
        sampling_crs = f"EPSG:{local_utm_epsg(longitude, latitude)}"
        coordinates = _square_plot_coordinates(longitude, latitude, float(plot["plot_area_m2"]))
        plot["sampling_crs"] = sampling_crs
        geometry = ee.Geometry.Polygon([coordinates], proj="EPSG:4326", geodesic=False)
        plot_id = str(plot["plot_id"])
        collection = ee.FeatureCollection([ee.Feature(geometry, {"plot_id": plot_id})])
        roi = geometry.bounds(maxError=100)
        prediction_image = engine.predict_for_region(
            roi=roi,
            year=year,
            start_month=1,
            end_month=12,
            cloud_threshold=MODEL_CLOUD_THRESHOLD,
            scale=MODEL_SCALE_M,
        )
        result = prediction_image.reduceRegions(
            collection=collection,
            reducer=reducer,
            scale=MODEL_SCALE_M,
            crs=sampling_crs,
            tileScale=4,
        ).getInfo()
        image_count = engine.last_s2_image_count
        if isinstance(image_count, int):
            image_counts.append(image_count)
        for feature in result.get("features", []):
            properties = feature.get("properties") or {}
            returned_plot_id = str(properties.get("plot_id", ""))
            if returned_plot_id != plot_id:
                continue
            prediction = properties.get("carbon_estimated_mean", properties.get("carbon_estimated", properties.get("mean")))
            if prediction is not None:
                number = float(prediction)
                if math.isfinite(number):
                    predictions[plot_id] = max(0.0, number)
            count = properties.get("carbon_estimated_count", properties.get("count"))
            if count is not None:
                pixel_counts[plot_id] = int(count)
    return predictions, max(image_counts) if image_counts else None, pixel_counts


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args: argparse.Namespace) -> dict[str, Any]:
    calibration = load_dahana(args.dahana_csv)
    validation = load_bu_dessy(args.bu_dessy_csv)
    if not validation:
        raise ValueError("The Bu Dessy file contains no plot")
    from app.core.config import get_settings
    from app.inference.carbon_inference import CarbonInferenceEngine
    from app.inference.carbon_model import CarbonEstimationModel
    from app.services.gee_service import _init_from_key_file

    settings = get_settings()
    model_path = Path(settings.model_path).expanduser().resolve() / f"{MODEL_NAME}.onnx"
    model = CarbonEstimationModel.load(str(model_path))
    metadata = model.metadata
    if metadata.get("gee_algorithm_type") != "linear_expression":
        raise ValueError("The chosen model must use the bounded linear-expression GEE inference path")
    engine = CarbonInferenceEngine(model_name=MODEL_NAME, model_path=str(model_path), quality_checks=False)
    _init_from_key_file(settings.gee_service_account, settings.gee_key_file, settings.gee_project_id)
    for year in sorted({int(plot["survey_year"]) for plot in calibration}):
        if year > datetime.now(UTC).year:
            raise ValueError("A field survey year cannot be later than the current year")
        year_plots = [plot for plot in calibration if int(plot["survey_year"]) == year]
        predictions, image_count, pixel_counts = _predict_plot_means(engine, year_plots, year)
        for plot in year_plots:
            prediction = predictions.get(str(plot["plot_id"]))
            plot.update(
                prediction_mg_c_ha=prediction,
                prediction_status="computed" if prediction is not None else "no_valid_pixels",
                prediction_year=year,
                source_images_used=image_count,
                model_scale_m=MODEL_SCALE_M,
                sampled_model_pixels=pixel_counts.get(str(plot["plot_id"])),
            )

    offset = fit_bias_offset(calibration)
    dahana_lopo = leave_one_plot_out_bias_offset(calibration)
    region = metadata.get("training_region") or {}
    for year in sorted({int(plot["survey_year"]) for plot in validation}):
        if year > datetime.now(UTC).year:
            raise ValueError("A field survey year cannot be later than the current year")
        year_plots = [plot for plot in validation if int(plot["survey_year"]) == year]
        predictions, image_count, pixel_counts = _predict_plot_means(engine, year_plots, year)
        for plot in year_plots:
            prediction = predictions.get(str(plot["plot_id"]))
            plot.update({
                "prediction_mg_c_ha": prediction,
                "dahana_offset_counterfactual_mg_c_ha": None if prediction is None else max(0.0, prediction + offset),
                "prediction_status": "computed" if prediction is not None else "no_valid_pixels",
                "prediction_year": year,
                "source_images_used": image_count,
                "model_scale_m": MODEL_SCALE_M,
                "sampled_model_pixels": pixel_counts.get(str(plot["plot_id"])),
                "inside_model_training_region": inside_training_region(plot, region),
            })
    predicted = [plot for plot in validation if plot["prediction_mg_c_ha"] is not None]
    if not predicted:
        raise ValueError("No Bu Dessy plot has valid model pixels; C13 metrics cannot be computed")
    observed = [float(plot["observed_mg_c_ha"]) for plot in predicted]
    raw = [float(plot["prediction_mg_c_ha"]) for plot in predicted]
    counterfactual = [float(plot["dahana_offset_counterfactual_mg_c_ha"]) for plot in predicted]
    outside = [plot for plot in predicted if plot["inside_model_training_region"] is False]
    inside = [plot for plot in predicted if plot["inside_model_training_region"] is True]
    raw_error = error_metrics(observed, raw)
    blockers = [
        "The 20 x 20 m field plots are smaller than the model's 30 m native analysis scale.",
        "Field biomass comes from allometric equations, not destructive sampling.",
    ]
    if len(predicted) == 1:
        blockers.insert(0, "Only one independent field validation plot is available.")
    if raw_error["r2"] is None or raw_error["r2"] <= 0:
        blockers.insert(0, "The model explains none of the between-plot variation in field carbon (R2 <= 0).")
    report = {
        "report_type": "savegeo_c13_preliminary_field_validation",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "status": "computed",
        "model": {
            "name": MODEL_NAME, "version": MODEL_VERSION,
            "status": "hold_not_eligible_for_activation",
            "provider": "SaveGeo CarbonInferenceEngine linear-expression raster inference",
            "target_pool": metadata.get("target_pool"),
            "training_year": metadata.get("training_year"),
            "training_region": metadata.get("training_region"),
            "training_cv_metrics": metadata.get("cv_metrics"),
            "carbon_fraction": CARBON_FRACTION,
            "native_scale_m": MODEL_SCALE_M,
            "model_artifact_sha256": metadata.get("artifact_sha256"),
            "model_file_sha256": _sha256(model_path),
            "field_support_note": "A metric square polygon is created from the measured plot area in local UTM coordinates, transformed to WGS84, then the predicted image is reduced with a mean over that exact footprint at the model's 30 m scale. The 20 x 20 m plot is smaller than a 30 m pixel, so this remains a coarse-support preliminary comparison and not a 20 m map validation.",
            "grid_alignment_note": "Each plot mean is reduced at the declared 30 m scale and that plot's local UTM CRS. Earth Engine therefore resamples the prediction image to an explicit metric analysis grid instead of silently using the first band's native projection.",
            "time_note": "The field files contain survey years but not dates. Each plot is compared with the annual prediction of its own survey year (2024 or 2026), later than this model's 2023 training year; the annual Sentinel-2 composite may include imagery acquired after the field visit.",
            "catalog_or_database_changed": False,
            "activation_eligible": False,
            "activation_blockers": blockers,
        },
        "calibration": {
            "dataset": "PT Dahana 2026 field inventory",
            "dataset_sha256": _sha256(args.dahana_csv),
            "n_plots_total": len(calibration),
            "n_plots_with_prediction": sum(row.get("prediction_mg_c_ha") is not None for row in calibration),
            "method": "additive mean residual offset; fitted on Dahana plots only",
            "offset_mg_c_ha": offset,
            "leave_one_plot_out_check": dahana_lopo,
            "transfer_policy": "Dahana's correction is not applied to Bu Dessy because it is a different site and no cross-site application domain has been approved.",
            "field_basis": "dry above-ground biomass; measured plot area from the approved CSV; standard carbon fraction 0.47",
            "plot_results": calibration,
        },
        "validation": {
            "dataset": "Bu Dessy field inventory, independent of Dahana calibration",
            "dataset_sha256": _sha256(args.bu_dessy_csv),
            "n_plots": len(validation),
            "n_plots_with_prediction": len(predicted),
            "n_locations": len({str(plot["location"]) for plot in predicted}),
            "field_basis": "dry above-ground biomass; 20 x 20 m (400 m2); standard carbon fraction 0.47",
            "observed_mg_c_ha": observed[0] if len(observed) == 1 else None,
            "observed_mean_mg_c_ha": sum(observed) / len(observed),
            "predicted_mean_mg_c_ha": sum(raw) / len(raw),
            "plot_result": predicted[0] if len(predicted) == 1 else None,
            "plot_results": validation,
            "raw_model_error": raw_error,
            "raw_model_error_outside_training_region": error_metrics(
                [float(p["observed_mg_c_ha"]) for p in outside], [float(p["prediction_mg_c_ha"]) for p in outside],
            ) if outside else None,
            "raw_model_error_inside_training_region": error_metrics(
                [float(p["observed_mg_c_ha"]) for p in inside], [float(p["prediction_mg_c_ha"]) for p in inside],
            ) if inside else None,
            "raw_model_error_by_location": metrics_by_location(predicted),
            "field_recalibration_leave_one_location_out": leave_one_location_out_recalibration(predicted),
            "dahana_offset_counterfactual_only": {
                **error_metrics(observed, counterfactual),
                "status": "out_of_domain_diagnostic_only",
                "eligible_for_model_selection": False,
                "reason": "The offset was fitted on Dahana plots and is outside that calibration site's domain; the value is shown only to document what the old cross-site adjustment would have done.",
            },
            "spatial_independence_note": "The field CSV is independent of the Dahana calibration data. Plots inside the model's training bounding box are not spatially independent of model training; plots outside it are reported separately.",
        },
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.replace(args.output)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dahana-csv", type=Path, default=Path("app/data/dmrv/pt_dahana_subang_field_inventory.csv"))
    parser.add_argument("--bu-dessy-csv", type=Path, default=Path("tests/fixtures/dmrv/bu_dessy_sample.csv"))
    parser.add_argument("--output", type=Path, default=Path("var/reports/c13_field_validation.json"))
    args = parser.parse_args()
    try:
        report = run(args)
    except Exception as exc:
        # Preserve a machine-readable evidence record when prerequisites are
        # missing. A blocked run must never look like a zero-error result.
        qualification = failure_qualification(exc)
        validation = load_bu_dessy(args.bu_dessy_csv)
        calibration = load_dahana(args.dahana_csv)
        report = {
            "report_type": "savegeo_c13_preliminary_field_validation",
            "created_at_utc": datetime.now(UTC).isoformat(),
            "status": "not_computed",
            "reason": str(exc) if isinstance(exc, ValueError) else "Earth Engine or model evaluation failed before valid plot predictions were returned",
            "error_class": type(exc).__name__,
            "model": {
                "name": MODEL_NAME,
                "version": MODEL_VERSION,
                "status": "offline_candidate_evaluation_no_activation",
            },
            "calibration": {
                "dataset": "PT Dahana 2026 field inventory",
                "n_plots": len(calibration),
                "n_plots_with_prediction": 0,
            },
            "validation": {
                "dataset": "Bu Dessy independent plot",
                "n_plots": len(validation),
                "observed_mg_c_ha": validation[0]["observed_mg_c_ha"] if len(validation) == 1 else None,
                "prediction_mg_c_ha": None,
                "bias_mg_c_ha": None,
                "rmse_mg_c_ha": None,
                "mae_mg_c_ha": None,
                "qualification": qualification,
            },
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        temporary = args.output.with_suffix(args.output.suffix + ".tmp")
        temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temporary.replace(args.output)
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        return 2
    validation_report = report["validation"]
    print(json.dumps({
        "status": report["status"],
        "calibration_plots": report["calibration"]["n_plots_with_prediction"],
        "bu_dessy_plots_with_prediction": validation_report["n_plots_with_prediction"],
        "bu_dessy_observed_mean_mg_c_ha": validation_report["observed_mean_mg_c_ha"],
        "bu_dessy_predicted_mean_mg_c_ha": validation_report["predicted_mean_mg_c_ha"],
        "raw_error": validation_report["raw_model_error"],
        "raw_error_outside_training_region": validation_report["raw_model_error_outside_training_region"],
        "field_recalibration_leave_one_location_out": {
            key: validation_report["field_recalibration_leave_one_location_out"].get(key)
            for key in ("status", "n_plots", "bias_mg_c_ha", "rmse_mg_c_ha", "mae_mg_c_ha", "r2")
        },
        "dahana_offset_counterfactual_only": validation_report["dahana_offset_counterfactual_only"],
        "output": str(args.output),
    }, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
