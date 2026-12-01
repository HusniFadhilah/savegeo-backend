"""Join verified field plot labels and tree rows to GEDI-backed GNSS plot features."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path


NUMERIC_FIELDS = (
    "circumference_cm",
    "dbh_cm",
    "agb_kg",
    "bgb_kg",
    "carbon_agb_kg",
    "carbon_bgb_kg",
    "source_report_agb_kg",
    "source_report_bgb_kg",
    "derived_agb_kg",
    "derived_bgb_kg",
    "carbon_fraction",
    "plot_area_m2",
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--tree-csv", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    geojson = json.loads(args.input.read_text(encoding="utf-8"))
    summary = json.loads(args.summary.read_text(encoding="utf-8"))
    fields = {item["plot_id"]: item for item in summary["plots"]}
    trees: dict[str, list[dict]] = {}
    with args.tree_csv.open("r", encoding="utf-8-sig", newline="") as stream:
        for raw in csv.DictReader(stream):
            record = dict(raw)
            for key in NUMERIC_FIELDS:
                if record.get(key) not in (None, ""):
                    record[key] = float(record[key])
            if record.get("survey_year"):
                record["survey_year"] = int(record["survey_year"])
            trees.setdefault(record["plot_id"], []).append(record)

    for feature in geojson.get("features", []):
        properties = feature.setdefault("properties", {})
        plot_id = properties.get("plot_id")
        field = fields[plot_id]
        plot_trees = trees.get(plot_id, [])
        if len(plot_trees) != int(field["tree_count"]):
            raise ValueError(f"{plot_id}: expected {field['tree_count']} trees, found {len(plot_trees)}")
        if properties.get("current_model_prediction") is None:
            raise ValueError(f"{plot_id}: missing GEDI prediction")
        properties.update(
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
                    "source_sha256": summary["source_sha256"],
                    "survey_year": 2026,
                    "agb_equation": "3.42 * DBH_cm^1.15",
                    "bgb_equation": "0.207 * DBH_cm^1.668",
                    "carbon_fraction": 0.47,
                    "area_source": "GNSS quadrilateral corners; shoelace area in EPSG:32748",
                    "gnss_polygon_area_m2": float(field["area_m2"]),
                    "tree_record_count": len(plot_trees),
                    "tree_inventory_embedded": True,
                },
                "tree_inventory": plot_trees,
            }
        )

    if len(geojson.get("features", [])) != 10:
        raise ValueError("Expected exactly 10 transect features")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(geojson, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "plots": 10, "trees": sum(map(len, trees.values()))}, indent=2))


if __name__ == "__main__":
    main()
