"""Repair the in-progress Dahana import from its verified source artifacts.

The first live API extraction produced a duplicate T1 because pending GeoJSON
plots were invisible to the CSV importer. This transactional repair only
accepts that known intermediate state (10 source geometries + one duplicate)
and recreates the 10 GNSS plots and 90 tree rows from the reviewed sources.
"""

from __future__ import annotations

import argparse
import json
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import get_settings
from app.db.models.carbon_calibration import (
    CarbonCalibrationDataset,
    CarbonCalibrationFile,
    FieldPlot,
    FieldTree,
)
from app.db.session import SessionLocal
from app.services import audit_service
from app.services.carbon_calibration_service import (
    build_plot_polygon,
    file_kind,
    plot_carbon_density,
    reconcile_tree_record,
    sha256_file,
    tree_carbon_from_dbh,
)


def copy_source_file(db, dataset: CarbonCalibrationDataset, source: Path, media_type: str) -> CarbonCalibrationFile:
    digest, size = sha256_file(source)
    duplicate = db.query(CarbonCalibrationFile).filter_by(dataset_pk=dataset.id, sha256=digest).first()
    if duplicate:
        return duplicate
    destination_dir = get_settings().upload_path / "carbon-calibration" / dataset.dataset_id
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / f"{uuid.uuid4().hex}_{source.name}"
    shutil.copy2(source, destination)
    stored = CarbonCalibrationFile(
        dataset_pk=dataset.id,
        source_name=source.name,
        stored_path=str(destination),
        media_type=media_type,
        size_bytes=size,
        sha256=digest,
        file_kind=file_kind(source.name),
        metadata_json={"status": "source_attached", "source_sha256": digest},
    )
    db.add(stored)
    db.flush()
    return stored


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset-id", default="dahana_subang_2026")
    parser.add_argument("--geojson", type=Path, required=True)
    parser.add_argument("--tree-csv", type=Path, required=True)
    parser.add_argument("--source-report", type=Path, required=True)
    args = parser.parse_args()

    geojson = json.loads(args.geojson.read_text(encoding="utf-8"))
    features = geojson.get("features", [])
    if len(features) != 10:
        raise ValueError(f"Expected 10 source transects, found {len(features)}")

    db = SessionLocal()
    try:
        dataset = db.query(CarbonCalibrationDataset).filter_by(dataset_id=args.dataset_id).first()
        if dataset is None:
            raise ValueError(f"Calibration dataset {args.dataset_id!r} does not exist")
        old_plots = db.query(FieldPlot).filter_by(dataset_pk=dataset.id).all()
        old_files = db.query(CarbonCalibrationFile).filter_by(dataset_pk=dataset.id).all()
        if len(old_plots) == 10 and len(old_files) >= 4:
            old_tree_count = (
                db.query(FieldTree)
                .join(FieldPlot, FieldTree.plot_pk == FieldPlot.id)
                .filter(FieldPlot.dataset_pk == dataset.id)
                .count()
            )
            if old_tree_count == 90:
                print(json.dumps({"status": "already_repaired", "plots": 10, "trees": 90}))
                return
        if len(old_plots) != 11 or len(old_files) != 2:
            raise ValueError(
                "Refusing to replace unexpected dataset state: expected the 11-plot/2-file import produced in this task, "
                f"found {len(old_plots)} plots and {len(old_files)} files."
            )
        old_ids = [plot.plot_id for plot in old_plots]
        if old_ids.count("T1") != 2 or len(set(old_ids)) != 10:
            raise ValueError(f"Intermediate plot IDs do not match the known T1 duplicate: {old_ids}")

        old_plot_pks = [plot.id for plot in old_plots]
        db.query(FieldTree).filter(FieldTree.plot_pk.in_(old_plot_pks)).delete(synchronize_session=False)
        db.query(FieldPlot).filter(FieldPlot.dataset_pk == dataset.id).delete(synchronize_session=False)
        db.flush()

        inserted_tree_count = 0
        reviewed_tree_count = 0
        output_plots = []
        for feature in features:
            properties = dict(feature.get("properties") or {})
            plot_id = str(properties.get("plot_id") or "").strip()
            if not plot_id:
                raise ValueError("Feature missing plot_id")
            geometry = feature.get("geometry") or {}
            coordinates = (geometry.get("coordinates") or [[]])[0]
            if geometry.get("type") != "Polygon" or len(coordinates) < 5:
                raise ValueError(f"{plot_id}: expected a closed four-corner polygon")
            area_m2 = build_plot_polygon(plot_id, coordinates[:-1], "EPSG:32748")["area_m2"]
            if area_m2 <= 0 or abs(area_m2 - 400) > 40:
                raise ValueError(f"{plot_id}: invalid GNSS polygon area {area_m2}")
            tree_rows = properties.get("tree_inventory") or []
            if not tree_rows:
                raise ValueError(f"{plot_id}: embedded tree inventory is empty")
            totals = {"agb_kg_plot": 0.0, "bgb_kg_plot": 0.0, "carbon_agb_kg_plot": 0.0, "carbon_bgb_kg_plot": 0.0}
            tree_records = []
            for row in tree_rows:
                dbh = float(row.get("dbh_cm") or 0)
                if dbh <= 0:
                    raise ValueError(f"{plot_id}/{row.get('tree_id')}: invalid DBH")
                calculated = tree_carbon_from_dbh(dbh)
                report_agb = row.get("source_report_agb_kg") or row.get("agb_kg")
                report_bgb = row.get("source_report_bgb_kg") or row.get("bgb_kg")
                reconciliation = reconcile_tree_record(
                    {"dbh_cm": dbh, "agb_kg": report_agb, "bgb_kg": report_bgb}
                )
                validation_status = reconciliation["status"]
                if validation_status != "match":
                    reviewed_tree_count += 1
                tree = FieldTree(
                    tree_id=str(row["tree_id"]),
                    species=row.get("species") or "Hevea brasiliensis",
                    circumference_cm=float(row["circumference_cm"]) if row.get("circumference_cm") is not None else None,
                    dbh_cm=dbh,
                    formula_version="dahana-2026-allometry-v1",
                    **calculated,
                    validation_status=validation_status,
                )
                # plot_pk is assigned after the FieldPlot is created below.
                tree_records.append((tree, calculated))

            for _tree, calculated in tree_records:
                totals["agb_kg_plot"] += calculated["agb_kg"]
                totals["bgb_kg_plot"] += calculated["bgb_kg"]
                totals["carbon_agb_kg_plot"] += calculated["carbon_agb_kg"]
                totals["carbon_bgb_kg_plot"] += calculated["carbon_bgb_kg"]
            area_ha = area_m2 / 10000
            totals["carbon_total_kg_plot"] = totals["carbon_agb_kg_plot"] + totals["carbon_bgb_kg_plot"]
            totals.update(
                {
                    "agb_kg_plot": totals["agb_kg_plot"],
                    "bgb_kg_plot": totals["bgb_kg_plot"],
                    "carbon_agb_mg_c_ha": plot_carbon_density(totals["carbon_agb_kg_plot"], area_ha),
                    "carbon_bgb_mg_c_ha": plot_carbon_density(totals["carbon_bgb_kg_plot"], area_ha),
                    "carbon_total_mg_c_ha": plot_carbon_density(totals["carbon_total_kg_plot"], area_ha),
                    "tree_count": len(tree_records),
                    "valid_alive_tree_count": len(tree_records) - sum(
                        tree.validation_status != "match" for tree, _ in tree_records
                    ),
                    "plot_area_source": "GNSS_polygon",
                    "sampling_method": "purposive",
                    "target_pool": "aboveground_biomass_carbon",
                    "reference_type": "field-derived allometric reference",
                    "allometry": {
                        "agb": "3.42 * DBH_cm^1.15",
                        "bgb": "0.207 * DBH_cm^1.668",
                        "carbon_fraction": 0.47,
                    },
                }
            )
            properties.update(totals)
            properties["coordinate_status"] = "valid"
            plot = FieldPlot(
                dataset_pk=dataset.id,
                plot_id=plot_id,
                geometry_original=feature,
                geometry_normalized=feature,
                crs="EPSG:32748",
                area_m2=area_m2,
                area_ha=area_ha,
                attributes=properties,
                qa_status="valid",
                source_document=args.source_report.name,
                source_table=f"Transek {plot_id[1:]}",
                survey_date="2026",
            )
            db.add(plot)
            db.flush()
            for tree, _ in tree_records:
                tree.plot_pk = plot.id
                db.add(tree)
            inserted_tree_count += len(tree_records)
            output_plots.append(
                {
                    "plot_id": plot_id,
                    "area_m2": area_m2,
                    "tree_count": len(tree_records),
                    "carbon_agb_mg_c_ha": properties["carbon_agb_mg_c_ha"],
                    "gedi_prediction_mg_c_ha": properties.get("current_model_prediction"),
                }
            )
        db.flush()

        csv_file = copy_source_file(db, dataset, args.tree_csv, "text/csv")
        report_file = copy_source_file(
            db,
            dataset,
            args.source_report,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        geojson_file = copy_source_file(db, dataset, args.geojson, "application/geo+json")

        dataset.manifest = {
            **(dataset.manifest or {}),
            "plot_count": 10,
            "target_pools": ["aboveground_biomass_carbon"],
            "plot_area_confirmed": True,
            "plot_area_m2": 400,
            "plot_area_source": "individual GNSS polygons; nominal plot size 20x20m",
            "nominal_sample_area_ha": 0.4,
            "measured_sample_area_ha": sum(plot.area_ha or 0 for plot in db.query(FieldPlot).filter_by(dataset_pk=dataset.id).all()),
            "prediction_reference": {"dataset": "GEDI_L4D", "year": 2023, "resolution_m": 30, "unit": "Mg C/ha"},
            "field_reference": {
                "survey_year": 2026,
                "agb_equation": "3.42 * DBH_cm^1.15",
                "bgb_equation": "0.207 * DBH_cm^1.668",
                "carbon_fraction": 0.47,
                "unsupported_pools": ["soil_organic_carbon", "litter_carbon", "deadwood_carbon"],
            },
        }
        dataset.status = "review"
        dataset.validation_report = {
            "status": "review",
            "file_count": len(dataset.files),
            "plot_count": 10,
            "independent_sample_count": 10,
            "tree_count": inserted_tree_count,
            "duplicate_plot_ids_removed": 1,
            "source_duplicates_removed": 0,
            "tree_rows_requiring_review": reviewed_tree_count,
            "warnings": [
                "The earlier extraction contained a duplicate T1 plot; the duplicate and its linked trees were replaced from source files.",
                "Sampling is purposive and ten plots are the independent calibration units.",
                "GEDI L4D is a 30 m raster while nominal field plots are 20 x 20 m; spatial support is limited.",
                "GEDI reference year 2023 precedes the 2026 field survey by three years.",
                "Only AGB carbon is calibrated; BGB is allometric and SOC/litter/deadwood are not measured.",
            ],
        }
        dataset.provenance = {
            **(dataset.provenance or {}),
            "repaired_at": datetime.now(UTC).isoformat(),
            "repair_method": "replace duplicate-prone first import with verified 10 GNSS plots and 90 field tree rows",
            "source_hashes": {
                "tree_inventory_csv": csv_file.sha256,
                "source_report_docx": report_file.sha256,
                "calibration_geojson": geojson_file.sha256,
            },
        }
        db.flush()
        audit_service.log_audit(
            db,
            dataset.owner_id,
            "calibration.dataset.repair_import",
            "carbon_calibration_dataset",
            str(dataset.id),
            {
                "dataset_id": dataset.dataset_id,
                "plot_count": 10,
                "tree_count": inserted_tree_count,
                "duplicate_plot_ids_removed": 1,
                "tree_rows_requiring_review": reviewed_tree_count,
            },
        )
        db.commit()
        print(
            json.dumps(
                {
                    "status": "repaired",
                    "dataset_id": dataset.dataset_id,
                    "plot_count": len(output_plots),
                    "tree_count": inserted_tree_count,
                    "tree_rows_requiring_review": reviewed_tree_count,
                    "files": [csv_file.to_dict(), report_file.to_dict(), geojson_file.to_dict()],
                    "plots": output_plots,
                },
                indent=2,
            )
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
