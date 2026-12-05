"""Live catalog-to-signed-artifact-to-GEE serving verification after activation.

Only reads local DB/provider, uses already authorized Semarang bbox and existing
three structures. Does not transmit source sample coordinates or holdout rows.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.audit_model_recovery import dump


def main():
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.services.gee_service import _stored_credential_candidates, _init_from_key_data, _init_from_key_file
    settings = get_settings()
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Loopback DB only")
        credentials = _stored_credential_candidates(db)
        if credentials:
            from app.services.storage_service import download_credential
            credential = credentials[0]
            initialized = _init_from_key_data(credential.client_email, download_credential(credential.bucket_path), credential.project_id)
        elif settings.gee_allow_legacy_plaintext_file_fallback and settings.gee_key_file:
            initialized = _init_from_key_file(settings.gee_service_account, settings.gee_key_file)
        else:
            initialized = False
    if not initialized:
        raise RuntimeError("No eligible provider credential")
    import ee
    from app.services.carbon_saved_models import saved_reference_models, saved_model_image
    from app.registries.carbon_pool_models import get_builtin_carbon_model
    from app.registries.carbon_dataset_registry import get_dataset_meta
    from app.services.gee_common import AnalysisError
    root = Path("var/model_recovery")
    ee.data.setDeadline(60000)
    results = []
    for activation in json.loads((root / "activation_results.json").read_text()):
        with SessionLocal() as db:
            public = saved_reference_models(name=activation["name"], db=db)
            model = get_builtin_carbon_model(activation["name"], db=db)
        if len(public) != 1 or not model:
            raise ValueError("Active release is absent from the actual serving catalog")
        info = model["metadata_json"]
        meta = get_dataset_meta(info["target_dataset_key"], info["reference_year"])
        roi = ee.Geometry.Rectangle([110.25, -7.15, 110.52, -6.9])
        image, details = saved_model_image(roi, model, meta, analysis_year=info["reference_year"])
        stats = image.reduceRegion(ee.Reducer.mean().combine(ee.Reducer.minMax(), sharedInputs=True).combine(
            ee.Reducer.count(), sharedInputs=True), roi, scale=info["sample_scale_m"], maxPixels=1_000_000, tileScale=4).getInfo()
        if not any(k.endswith("_count") and v > 0 for k, v in stats.items()):
            raise ValueError("Active serving produced no valid predictions")
        descriptor = image.getMapId({"min": 0, "max": 120})
        negatives = {}
        for name, geometry, year, dataset in (
            ("year_2026", roi, 2026, meta),
            ("outside_java", ee.Geometry.Rectangle([120, -4, 120.1, -3.9]), info["reference_year"], meta),
            ("wrong_target_unit", roi, info["reference_year"], {**meta, "unit": "Mg/ha"}),
        ):
            try:
                saved_model_image(geometry, model, dataset, analysis_year=year)
            except AnalysisError:
                negatives[name] = True
            else:
                negatives[name] = False
        if not all(negatives.values()):
            raise ValueError("A signed scope restriction was bypassed")
        result = {"id": activation["id"], "name": activation["name"], "artifact_sha256": model["artifact_sha256"],
                  "approval_digest": model["approval_digest"], "catalog_visible": True, "active_saved_model_inference_pass": True,
                  "source_year": info["reference_year"], "semarang_bbox_statistics_mg_c_ha": stats,
                  "map_descriptor_created": bool(descriptor.get("mapid")), "scope_rejection_checks": negatives,
                  "feature_support_m": details["reference_support_m"], "independent_human_review": False,
                  "scope": "Actual active serving service and live GEE; not an HTTP/browser or administrative-polygon test"}
        if not result["map_descriptor_created"]:
            raise ValueError("Map descriptor was not created")
        results.append(result)
        dump(root / "active_serving_probe.json", results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
