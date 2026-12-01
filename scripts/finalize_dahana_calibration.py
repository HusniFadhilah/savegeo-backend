"""Persist and export the final auditable Dahana calibration record."""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import requests

from app.db.models.carbon_calibration import (
    CarbonCalibrationDataset,
    CarbonCalibrationModel,
    CarbonCalibrationRun,
    FieldPlot,
    FieldTree,
)
from app.db.session import SessionLocal
from app.services import audit_service


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset-id", default="dahana_subang_2026")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api", default=os.getenv("SAVEGEO_API_URL", "http://localhost:8086/api"))
    args = parser.parse_args()

    username, password = os.getenv("SAVEGEO_ADMIN_USERNAME"), os.getenv("SAVEGEO_ADMIN_PASSWORD")
    if not username or not password:
        raise RuntimeError("Set SAVEGEO_ADMIN_USERNAME and SAVEGEO_ADMIN_PASSWORD")
    api = args.api.rstrip("/")
    session = requests.Session()
    session.headers.update({"Origin": "http://localhost:3000", "Referer": "http://localhost:3000/"})
    login = session.post(f"{api}/admin/auth/login", json={"username": username, "password": password}, timeout=30)
    login.raise_for_status()
    validation_response = session.post(
        f"{api}/admin/carbon-calibration/datasets/{args.dataset_id}/validate", timeout=60
    )
    validation_response.raise_for_status()
    validation = validation_response.json()

    db = SessionLocal()
    try:
        dataset = db.query(CarbonCalibrationDataset).filter_by(dataset_id=args.dataset_id).first()
        if not dataset:
            raise ValueError(f"Dataset {args.dataset_id!r} not found")
        plots = db.query(FieldPlot).filter_by(dataset_pk=dataset.id).order_by(FieldPlot.plot_id).all()
        plot_ids = [plot.plot_id for plot in plots]
        tree_count = (
            db.query(FieldTree)
            .join(FieldPlot, FieldTree.plot_pk == FieldPlot.id)
            .filter(FieldPlot.dataset_pk == dataset.id)
            .count()
        )
        duplicate_plot_ids = sorted({plot_id for plot_id in plot_ids if plot_ids.count(plot_id) > 1})
        duplicate_tree_ids = (
            db.query(FieldTree.plot_pk, FieldTree.tree_id)
            .join(FieldPlot, FieldTree.plot_pk == FieldPlot.id)
            .filter(FieldPlot.dataset_pk == dataset.id)
            .group_by(FieldTree.plot_pk, FieldTree.tree_id)
            .having(__import__("sqlalchemy").func.count() > 1)
            .all()
        )
        if len(plots) != 10 or len(set(plot_ids)) != 10 or tree_count != 90 or duplicate_plot_ids or duplicate_tree_ids:
            raise ValueError(
                f"Final data integrity failed: plots={len(plots)}, trees={tree_count}, "
                f"duplicate_plot_ids={duplicate_plot_ids}, duplicate_tree_ids={duplicate_tree_ids}"
            )
        if validation.get("status") != "valid" or validation.get("independent_sample_count") != 10:
            raise ValueError(f"Dataset validation is not valid: {validation}")

        runs = (
            db.query(CarbonCalibrationRun)
            .filter_by(dataset_pk=dataset.id)
            .order_by(CarbonCalibrationRun.created_at.desc())
            .all()
        )
        selected_runs = {}
        for method in ("baseline", "linear_calibration"):
            run = next((item for item in runs if item.method == method and item.status == "complete"), None)
            if run is None or (run.metrics or {}).get("n_plots") != 10:
                raise ValueError(f"No completed 10-plot {method} run exists")
            model = db.query(CarbonCalibrationModel).filter_by(run_id=run.id).first()
            if method == "linear_calibration":
                if model is None:
                    raise ValueError("Completed LOPO run has no calibration artifact")
                if model.status != "experimental" or model.is_active:
                    raise ValueError("Calibration artifact lifecycle must remain experimental and inactive")
                metadata = dict(model.metadata_json or {})
                metadata["independent_sample_count"] = len((run.metrics or {}).get("rows", []))
                metadata["validation_sample_unit"] = "plot-level out-of-fold predictions"
                metadata["external_holdout_validation"] = False
                model.metadata_json = metadata
            selected_runs[method] = {
                **run.to_dict(),
                "model": model.to_dict() if model else None,
            }

        validation_report = dict(dataset.validation_report or {})
        validation_report["calibration"] = {
            "target_pool": "aboveground_biomass_carbon",
            "independent_sample_unit": "plot",
            "plot_count": 10,
            "tree_count": 90,
            "baseline_run_id": selected_runs["baseline"]["id"],
            "lopo_run_id": selected_runs["linear_calibration"]["id"],
            "baseline_metrics": {
                key: selected_runs["baseline"]["metrics"].get(key)
                for key in ("r2", "rmse", "mae", "bias")
            },
            "lopo_metrics": {
                key: selected_runs["linear_calibration"]["metrics"].get(key)
                for key in ("r2", "rmse", "mae", "bias", "calibration_intercept", "calibration_slope")
            },
            "deployment_decision": "not_approved_low_out_of_fold_r2_and_limited_spatial_temporal_support",
        }
        validation_report["warnings"] = list(
            dict.fromkeys(
                (validation_report.get("warnings") or [])
                + [
                    "GEDI L4D 2023 reference raster is 30 m; Dahana plots are approximately 20 x 20 m.",
                    "Reference data precedes 2026 field measurements by three years.",
                    "LOPO improves RMSE but still has negative R-squared; do not deploy this calibration.",
                    "Ten purposively selected plots are not an independent external holdout.",
                ]
            )
        )
        dataset.validation_report = validation_report
        dataset.status = "validated"
        dataset.provenance = {
            **(dataset.provenance or {}),
            "calibrated_at": datetime.now(UTC).isoformat(),
            "calibration_decision": "experimental_inactive",
        }
        if not (dataset.provenance or {}).get("calibrated_at"):
            audit_service.log_audit(
                db,
                dataset.owner_id,
                "calibration.dataset.finalize",
                "carbon_calibration_dataset",
                str(dataset.id),
                {
                    "dataset_id": dataset.dataset_id,
                    "plot_count": len(plots),
                    "tree_count": tree_count,
                    "calibration_status": "experimental_inactive",
                },
            )
        db.commit()

        areas = [float(plot.area_m2) for plot in plots if plot.area_m2 is not None]
        plot_rows = []
        for plot in plots:
            attrs = plot.attributes or {}
            plot_rows.append(
                {
                    "plot_id": plot.plot_id,
                    "area_m2": plot.area_m2,
                    "tree_count": attrs.get("tree_count"),
                    "field_agb_carbon_mg_c_ha": attrs.get("carbon_agb_mg_c_ha"),
                    "gedi_l4d_prediction_mg_c_ha": attrs.get("current_model_prediction"),
                }
            )
        result = {
            "dataset_id": dataset.dataset_id,
            "dataset_status": dataset.status,
            "file_count": len(dataset.files),
            "plot_count": len(plots),
            "unique_plot_count": len(set(plot_ids)),
            "tree_count": tree_count,
            "duplicate_plot_ids": duplicate_plot_ids,
            "duplicate_tree_ids": len(duplicate_tree_ids),
            "tree_rows_requiring_review": db.query(FieldTree)
            .join(FieldPlot, FieldTree.plot_pk == FieldPlot.id)
            .filter(FieldPlot.dataset_pk == dataset.id, FieldTree.validation_status != "match")
            .count(),
            "area_m2_range": [min(areas), max(areas)],
            "measured_sample_area_ha": sum(areas) / 10000,
            "validation": validation_report,
            "runs": selected_runs,
            "plots": plot_rows,
            "files": [
                {
                    "source_name": item.source_name,
                    "sha256": item.sha256,
                    "file_kind": item.file_kind,
                }
                for item in dataset.files
            ],
            "model_activation": "inactive; experimental only",
            "limitations": [
                "GEDI L4D is 30 m, compared with nominal 20 x 20 m field plots.",
                "GEDI reference year is 2023; field measurements are from 2026.",
                "Sampling is purposive; LOPO is exploratory and not an independent external validation.",
                "Only AGB carbon is calibrated. BGB is allometric; SOC, litter, and deadwood were not measured.",
            ],
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        def serializer(value):
            return value.isoformat() if hasattr(value, "isoformat") else str(value)

        encoded = json.dumps(result, indent=2, default=serializer)
        args.output.write_text(encoded, encoding="utf-8")
        print(encoded)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    main()
