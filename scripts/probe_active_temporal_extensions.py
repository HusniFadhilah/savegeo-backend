"""Live 2026 probe of the explicitly signed exploratory serving releases.

Uses the actual catalog, current approval/signature checks and saved_model_image.
Only the previously authorized Semarang bbox and three frozen model artifacts
are submitted to GEE; no source coordinates, holdout rows or labels are sent.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.audit_model_recovery import dump


def main():
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.services.gee_service import _init_from_key_data, _init_from_key_file, _stored_credential_candidates

    settings = get_settings()
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Loopback database required for provider credential lookup")
        credentials = _stored_credential_candidates(db)
        if credentials:
            from app.services.storage_service import download_credential
            credential = credentials[0]
            initialized = _init_from_key_data(credential.client_email,
                download_credential(credential.bucket_path), credential.project_id)
        elif settings.gee_allow_legacy_plaintext_file_fallback and settings.gee_key_file:
            initialized = _init_from_key_file(settings.gee_service_account, settings.gee_key_file)
        else:
            initialized = False
    if not initialized:
        raise RuntimeError("No eligible configured GEE credential")

    import ee
    from app.registries.carbon_dataset_registry import get_dataset_meta
    from app.registries.carbon_pool_models import get_builtin_carbon_model
    from app.services.carbon_saved_models import saved_model_image, saved_reference_models
    from app.services.gee_common import AnalysisError

    ee.data.setDeadline(60000)
    activation = json.loads(Path("var/model_recovery/temporal_extensions/activation_results.json").read_text(encoding="utf-8"))
    roi = ee.Geometry.Rectangle([110.25, -7.15, 110.52, -6.9])
    results = []
    for item in activation:
        with SessionLocal() as db:
            public = saved_reference_models(name=item["name"], db=db)
            model = get_builtin_carbon_model(item["name"], db=db)
        if len(public) != 1 or not model:
            raise ValueError(f"Active exploratory model {item['id']} is missing from serving catalog")
        info = model["metadata_json"]
        if info["inference_contract"]["analysis_years"] != [2026]:
            raise ValueError("Signed exploratory scope does not match requested year")
        meta = get_dataset_meta(info["target_dataset_key"], info["reference_year"])
        image, details = saved_model_image(roi, model, meta, analysis_year=2026)
        stats = image.reduceRegion(
            ee.Reducer.mean().combine(ee.Reducer.minMax(), sharedInputs=True).combine(ee.Reducer.count(), sharedInputs=True),
            roi, scale=info["sample_scale_m"], maxPixels=1_000_000, tileScale=4,
        ).getInfo()
        if not any(key.endswith("_count") and value > 0 for key, value in stats.items()):
            raise ValueError("2026 exploratory inference produced no valid pixels in the approved Semarang bbox")
        descriptor = image.getMapId({"min": 0, "max": 120})
        negatives = {}
        for name, geometry, year, dataset in (
            ("year_2027", roi, 2027, meta),
            ("outside_java", ee.Geometry.Rectangle([120, -4, 120.1, -3.9]), 2026, meta),
            ("wrong_target_unit", roi, 2026, {**meta, "unit": "Mg/ha"}),
        ):
            try:
                saved_model_image(geometry, model, dataset, analysis_year=year)
            except AnalysisError:
                negatives[name] = True
            else:
                negatives[name] = False
        if not all(negatives.values()):
            raise ValueError("A signed year, geographic, or target-unit restriction was bypassed")
        result = {
            "id": item["id"], "name": item["name"], "display_name": item["display_name"],
            "artifact_sha256": item["artifact_sha256"], "approval_digest": model["approval_digest"],
            "catalog_visible": True, "active_saved_model_inference_pass": True,
            "analysis_year": 2026, "reference_year": info["reference_year"],
            "temporal_extrapolation": details["temporal_extrapolation"],
            "temporal_validation_status": details["temporal_validation_status"],
            "year_composite_status": details["year_composite_status"],
            "validation_note": details["validation_note"],
            "semarang_bbox_statistics_mg_c_ha": stats,
            "map_descriptor_created": bool(descriptor.get("mapid")),
            "scope_rejection_checks": negatives,
            "feature_support_m": details["reference_support_m"],
            "independent_human_review": False,
            "scope": "Actual active serving service and live GEE; Semarang bbox, not an administrative-polygon, HTTP/browser, or field-accuracy test",
        }
        if not result["map_descriptor_created"]:
            raise ValueError("GEE map descriptor creation failed")
        results.append(result)
        dump(Path("var/model_recovery/temporal_extensions/active_serving_probe.json"), results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
