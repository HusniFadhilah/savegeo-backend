"""Read-only provider probe; does not activate or attest model accuracy."""
import json
import argparse
from pathlib import Path

from scripts.audit_model_recovery import dump


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", action="store_true", help="Research-only GEE parity and reference-year Semarang inference")
    parser.add_argument("--release-contracts", action="store_true", help="Use verified extraction contract from review packets")
    args = parser.parse_args()
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.services.gee_service import _stored_credential_candidates, _init_from_key_data, _init_from_key_file
    result = {"type": "provider_connectivity_and_predictor_probe", "model_end_to_end": "blocked_no_trusted_active_release",
              "aoi_probes": []}
    try:
        settings = get_settings()
        initialized = False
        with SessionLocal() as db:
            if db.get_bind().url.host not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Probe permits local DB only")
            credentials = _stored_credential_candidates(db)
            if credentials:
                from app.services.storage_service import download_credential
                credential = credentials[0]
                initialized = _init_from_key_data(credential.client_email, download_credential(credential.bucket_path), credential.project_id)
            elif settings.gee_allow_legacy_plaintext_file_fallback and settings.gee_key_file:
                initialized = _init_from_key_file(settings.gee_service_account, settings.gee_key_file)
        if not initialized:
            result["status"] = "blocked_no_eligible_configured_provider_credential"
        else:
            import ee
            from app.services.carbon_pool_service import _landsat_predictors
            ee.data.setDeadline(30000)
            for name, bounds in {"semarang_bbox_not_admin_polygon": [110.25, -7.15, 110.52, -6.9],
                "small_aoi": [110.43, -7.08, 110.45, -7.06], "outside_java_release": [120, -4, 120.1, -3.9],
                "large_aoi": [105, -9, 115, -5.5]}.items():
                roi = ee.Geometry.Rectangle(bounds)
                image = _landsat_predictors(roi, 2023)
                count = image.sample(region=roi, scale=300, numPixels=20, seed=42, geometries=False).size().getInfo()
                result["aoi_probes"].append({"name": name, "valid_predictor_samples_max_approx_20": count})
            result["status"] = "predictor_probes_completed_not_model_inference"
            if args.models:
                import numpy as np
                import pandas as pd
                from app.inference.safe_ensemble import parse_ensemble, predict_ensemble
                from app.services.carbon_saved_models import ensemble_image, predictors
                result["research_model_probes"] = []
                for card in json.loads(Path("var/model_recovery/new_builds.json").read_text()):
                    folder = Path("var/model_recovery/new_builds") / card["name"]
                    metadata = json.loads((folder / "metadata.json").read_text())
                    if args.release_contracts:
                        metadata = json.loads((Path("var/model_recovery/release_packets") / card["name"] / "metadata.scope-proposed.json").read_text())
                    names = metadata["feature_names"]
                    raw = (folder / metadata["frozen_ensemble_file"]).read_bytes()
                    artifact, _ = parse_ensemble(raw, names)
                    if artifact["algorithm"] not in {"random_forest", "extra_trees"}:
                        raise ValueError("Research FC parity currently supports forest candidates only")
                    frame = pd.read_csv(folder / "holdout.csv").iloc[:24]
                    collection = ee.FeatureCollection([ee.Feature(None, {
                        **{name: float(np.float32(row[name])) for name in names}, "sample_id": int(index)})
                        for index, row in frame.iterrows()])
                    checked = collection.classify(ee.Classifier.decisionTreeEnsemble(artifact["trees"]).setOutputMode("REGRESSION"), "prediction").getInfo()
                    checked = sorted(checked["features"], key=lambda f: f["properties"]["sample_id"])
                    remote = np.maximum(0, [item["properties"]["prediction"] for item in checked])
                    local = predict_ensemble(raw, names, frame[names].to_numpy())
                    error = float(np.max(np.abs(remote-local)))
                    semarang = ee.Geometry.Rectangle([110.25, -7.15, 110.52, -6.9])
                    features = predictors(semarang, metadata["covariate_year"], names,
                                          preprocessing_version=metadata["inference_contract"]["preprocessing_version"]).reproject(
                        crs="EPSG:4326", scale=metadata["sample_scale_m"])
                    predicted = ensemble_image(features, artifact)
                    statistics = predicted.reduceRegion(reducer=ee.Reducer.mean().combine(ee.Reducer.minMax(), sharedInputs=True),
                        geometry=semarang, scale=metadata["sample_scale_m"], maxPixels=1_000_000, tileScale=4).getInfo()
                    result["research_model_probes"].append({"name": card["name"], "artifact_sha256": card["artifact_sha256"],
                        "preprocessing_version": metadata["inference_contract"]["preprocessing_version"],
                        "year": metadata["covariate_year"], "feature_grid_scale_m": metadata["sample_scale_m"],
                        "feature_parity_scope": "constant feature FC numeric parity; does not independently validate feature extraction",
                        "gee_local_prediction_max_abs_error": error, "parity_pass_at_1e_4": error <= 1e-4,
                        "semarang_bbox_statistics_mg_c_ha": statistics,
                        "serving_status": "offline_research_probe_only_no_registry_activation"})
                    print(json.dumps({"candidate": card["name"], "gee_parity_max_error": error}), flush=True)
                result["status"] = "research_reference_year_model_probes_completed"
    except Exception as exc:  # retain bounded failure class; no credential paths/messages
        result["status"] = "provider_probe_failed"
        result["error_type"] = type(exc).__name__
    dump(Path("var/model_recovery/provider_probe.json"), result)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
