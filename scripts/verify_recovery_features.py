"""Compare retained public-reference sample features with live serving extraction.

Read-only DB/provider access; no signing, registry writes or activation. Only
coordinates and integer sample IDs are sent, not reference labels or credentials
in outputs. Outputs retain source/artifact hashes and feature-level differences.
"""
from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.audit_model_recovery import digest, dump


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=24)
    parser.add_argument("--legacy-l8", action="store_true", help="Verify the original LC08-only extraction, without LC09")
    args = parser.parse_args()
    if not 1 <= args.samples <= 5000:
        raise ValueError("Sample count must be 1..5000")
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.services.gee_service import _stored_credential_candidates, _init_from_key_data, _init_from_key_file
    settings = get_settings()
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Only local DB credential lookup is permitted")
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
    from app.inference.safe_ensemble import predict_ensemble
    from app.services.carbon_saved_models import (predictors, PREPROCESSING_VERSION, PREDICTOR_CONTRACT,
                                                LEGACY_L8_PREPROCESSING_VERSION, LEGACY_L8_PREDICTOR_CONTRACT)
    version = LEGACY_L8_PREPROCESSING_VERSION if args.legacy_l8 else PREPROCESSING_VERSION
    descriptor = LEGACY_L8_PREDICTOR_CONTRACT if args.legacy_l8 else PREDICTOR_CONTRACT
    ee.data.setDeadline(60000)
    root = Path("var/model_recovery")
    report = {"schema": "savegeo-feature-extraction-verification/v1", "created_at": datetime.now(UTC).isoformat(),
              "preprocessing_version": version, "predictors": descriptor,
              "absolute_tolerance": 1e-5, "relative_tolerance": 1e-5, "candidates": [],
              "scope": "Live source-year features at deterministic retained public-reference sample coordinates; no temporal or field accuracy assertion"}
    for card in json.loads((root / "new_builds.json").read_text()):
        folder = root / "new_builds" / card["name"]
        meta = json.loads((folder / "metadata.json").read_text())
        source = Path("var/training_runs/carbon_reference_20261009") / f"{meta['target_dataset_key']}_{meta['reference_year']}.csv"
        names = meta["feature_names"]
        frame = pd.read_csv(source).replace([-999999, np.inf, -np.inf], np.nan).dropna(subset=names + ["longitude", "latitude"])
        frame = frame.iloc[np.unique(np.linspace(0, len(frame)-1, min(args.samples, len(frame)), dtype=int))].reset_index(drop=True)
        region = ee.Geometry.Rectangle(meta["training_bbox"], proj="EPSG:4326", geodesic=False)
        image = predictors(region, meta["covariate_year"], names, preprocessing_version=version).reproject(crs="EPSG:4326", scale=meta["sample_scale_m"]).toFloat()
        points = ee.FeatureCollection([ee.Feature(ee.Geometry.Point([float(row.longitude), float(row.latitude)]), {"sample_id": int(i)})
                                      for i, row in frame.iterrows()])
        features = image.sampleRegions(collection=points, properties=["sample_id"], scale=meta["sample_scale_m"],
                                       projection=ee.Projection("EPSG:4326").atScale(meta["sample_scale_m"]), geometries=False, tileScale=4).getInfo()["features"]
        values = {int(f["properties"]["sample_id"]): f["properties"] for f in features}
        retained = sorted(values)
        actual = np.array([[values[i][name] for name in names] for i in retained])
        expected = frame.iloc[retained][names].to_numpy(dtype=np.float32).astype(float)
        per_feature = {}
        if len(actual):
            for j, name in enumerate(names):
                error = np.abs(actual[:, j]-expected[:, j])
                per_feature[name] = {"max_abs_error": float(error.max()), "mean_abs_error": float(error.mean()),
                                     "pass": bool(np.allclose(actual[:, j], expected[:, j], atol=1e-5, rtol=1e-5))}
            raw = (folder / meta["frozen_ensemble_file"]).read_bytes()
            prediction_error = np.abs(predict_ensemble(raw, names, actual)-predict_ensemble(raw, names, expected))
            prediction_drift = {"max_abs_mg_c_ha": float(prediction_error.max()), "mean_abs_mg_c_ha": float(prediction_error.mean())}
        else:
            prediction_drift = None
        passed = len(retained) == len(frame) and all(item["pass"] for item in per_feature.values())
        entry = {"name": card["name"], "artifact_sha256": card["artifact_sha256"], "source_sha256": digest(source),
                 "preprocessing_version": version, "predictors": descriptor,
                 "year": meta["covariate_year"], "feature_grid": meta["inference_contract"]["feature_grid"],
                 "requested_samples": len(frame), "returned_samples": len(retained), "features": per_feature,
                 "prediction_drift_from_feature_extraction": prediction_drift, "pass": passed}
        comparison = frame.iloc[retained][["longitude", "latitude"] + names].copy()
        for j, name in enumerate(names):
            comparison[f"live_{name}"] = actual[:, j] if len(actual) else []
        comparison.to_csv(folder / "feature_extraction_comparison.csv", index=False)
        entry["comparison_sha256"] = digest(folder / "feature_extraction_comparison.csv")
        dump(folder / "feature_extraction_verification.json", entry)
        report["candidates"].append(entry)
        dump(root / "feature_extraction_verification.json", report)
        print(json.dumps(entry), flush=True)
    report["pass"] = all(item["pass"] for item in report["candidates"])
    dump(root / "feature_extraction_verification.json", report)


if __name__ == "__main__":
    main()
