"""Extract a GEDI L4D AGB-carbon baseline for each Dahana GNSS transect."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import requests
from pyproj import Transformer


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--field-summary", type=Path)
    parser.add_argument("--tree-csv", type=Path)
    parser.add_argument("--api", default=os.getenv("SAVEGEO_API_URL", "http://localhost:8086/api"))
    parser.add_argument("--dataset", default="GEDI_L4D")
    parser.add_argument("--dataset-year", type=int, default=2023)
    args = parser.parse_args()

    username = os.getenv("SAVEGEO_ADMIN_USERNAME")
    password = os.getenv("SAVEGEO_ADMIN_PASSWORD")
    if not username or not password:
        raise RuntimeError("Set SAVEGEO_ADMIN_USERNAME and SAVEGEO_ADMIN_PASSWORD for authenticated API access")

    feature_collection = json.loads(args.input.read_text(encoding="utf-8"))
    field_summary = {}
    if args.field_summary:
        summary_payload = json.loads(args.field_summary.read_text(encoding="utf-8"))
        field_summary = {item["plot_id"]: item for item in summary_payload.get("plots", [])}
    tree_inventory: dict[str, list[dict]] = {}
    if args.tree_csv:
        with args.tree_csv.open("r", encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                for key in (
                    "circumference_cm", "dbh_cm", "agb_kg", "bgb_kg", "carbon_agb_kg",
                    "carbon_bgb_kg", "source_report_agb_kg", "source_report_bgb_kg",
                    "derived_agb_kg", "derived_bgb_kg", "carbon_fraction", "plot_area_m2",
                ):
                    if row.get(key):
                        row[key] = float(row[key])
                if row.get("tree_id"):
                    row["tree_id"] = str(row["tree_id"])
                tree_inventory.setdefault(row["plot_id"], []).append(row)
    to_wgs84 = Transformer.from_crs("EPSG:32748", "EPSG:4326", always_xy=True)
    session = requests.Session()
    session.headers.update({"Origin": "http://localhost:3000", "Referer": "http://localhost:3000/"})
    login = session.post(
        f"{args.api.rstrip('/')}/admin/auth/login",
        json={"username": username, "password": password},
        timeout=30,
    )
    login.raise_for_status()
    if login.json().get("requires_mfa") or login.json().get("mfa_required"):
        raise RuntimeError("Admin login requires MFA; no prediction extraction was started")

    predictions = []
    for index, feature in enumerate(feature_collection.get("features", [])):
        plot_id = (feature.get("properties") or {}).get("plot_id")
        projected_ring = feature["geometry"]["coordinates"][0]
        wgs84_ring = [list(to_wgs84.transform(float(x), float(y))) for x, y in projected_ring]
        request_body = {
            "aoi": {
                "geojson": {
                    "type": "Polygon",
                    "coordinates": [wgs84_ring],
                }
            },
            "reference_dataset": args.dataset,
            "dataset_year": args.dataset_year,
            "reference_only": True,
            "clip_to_aoi": True,
            "scale": 30,
        }
        response = session.post(f"{args.api.rstrip('/')}/analyze/carbon", json=request_body, timeout=180)
        if not response.ok:
            raise RuntimeError(f"GEDI extraction failed for {plot_id}: HTTP {response.status_code}; {response.text[:800]}")
        payload = response.json()
        reference = payload.get("carbon_reference") or {}
        stats = reference.get("statistics") or (payload.get("carbon_estimated") or {}).get("statistics") or {}
        mean = stats.get("mean")
        if mean is None or not math.isfinite(float(mean)):
            raise RuntimeError(f"GEDI has no valid AGB carbon pixels for {plot_id}; returned statistics={stats}")
        record = {
            "plot_id": plot_id,
            "prediction_mean_mg_c_ha": float(mean),
            "prediction_std_dev_mg_c_ha": stats.get("std_dev"),
            "prediction_min_mg_c_ha": stats.get("min"),
            "prediction_max_mg_c_ha": stats.get("max"),
            "unit": reference.get("unit") or (payload.get("carbon_estimated") or {}).get("unit"),
            "dataset": args.dataset,
            "dataset_year": args.dataset_year,
            "resolution_m": reference.get("resolution"),
            "target_pool": reference.get("target_pool"),
            "model_info": payload.get("model_info"),
            "area_info": payload.get("area_info"),
        }
        predictions.append(record)
        props = feature.setdefault("properties", {})
        props["current_model_prediction"] = float(mean)
        props["current_model_predictions"] = {"aboveground_biomass_carbon": float(mean)}
        props["prediction_reference"] = {
            "dataset": args.dataset,
            "year": args.dataset_year,
            "unit": record["unit"],
            "target_pool": "aboveground_biomass_carbon",
            "method": "direct raster mean over GNSS polygon",
            "spatial_resolution_m": record["resolution_m"],
            "field_plot_nominal_size_m": [20, 20],
        }
        field = field_summary.get(plot_id)
        trees = tree_inventory.get(plot_id, [])
        if field is not None:
            props.update(
                {
                    "carbon_agb_mg_c_ha": float(field["carbon_agb_mg_c_ha"]),
                    "carbon_bgb_mg_c_ha": float(field["carbon_bgb_mg_c_ha"]),
                    "carbon_total_mg_c_ha": float(field["carbon_agb_mg_c_ha"] + field["carbon_bgb_mg_c_ha"]),
                    "tree_count": int(field["tree_count"]),
                    "sampling_method": "purposive",
                    "coordinate_status": "valid",
                    "field_reference_type": "recomputed allometric plot reference",
                    "density_class": field["density_class"],
                    "field_reference_provenance": {
                        "source_document": "Laporan Survei PT Dahana.docx",
                        "source_sha256": (summary_payload.get("source_sha256") if args.field_summary else None),
                        "survey_year": 2026,
                        "agb_equation": "3.42 * DBH_cm^1.15",
                        "bgb_equation": "0.207 * DBH_cm^1.668",
                        "carbon_fraction": 0.47,
                        "area_source": "GNSS quadrilateral corners; shoelace area in EPSG:32748",
                        "gnss_polygon_area_m2": float(field["area_m2"]),
                        "tree_record_count": len(trees),
                        "tree_inventory_embedded": True,
                    },
                    "tree_inventory": trees,
                }
            )
        print(json.dumps({"plot_id": plot_id, "mean_mg_c_ha": mean, "std_dev": record["prediction_std_dev_mg_c_ha"]}))
        if index + 1 < len(feature_collection.get("features", [])):
            time.sleep(0.25)

    if len(predictions) != 10:
        raise RuntimeError(f"Expected predictions for 10 transects, got {len(predictions)}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat()
    result = {
        "schema": "dahana-carbon-reference-extraction/v1",
        "extracted_at": stamp,
        "reference_dataset": args.dataset,
        "reference_year": args.dataset_year,
        "target_pool": "aboveground_biomass_carbon",
        "unit": "Mg C/ha",
        "method": "GEE reference-only raster mean clipped to GNSS plot polygon",
        "support_warning": "GEDI L4D is 30 m and the field plots are nominally 20 x 20 m; pixel support and GEDI imputation should be reviewed before interpreting calibration metrics.",
        "predictions": predictions,
    }
    (args.output_dir / "pt_dahana_subang_2026_gedi_l4d_predictions.json").write_text(
        json.dumps(result, indent=2), encoding="utf-8"
    )
    (args.output_dir / "pt_dahana_subang_2026_transects_with_gedi.geojson").write_text(
        json.dumps(feature_collection, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
