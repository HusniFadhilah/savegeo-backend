"""Build new review-only ensembles from numeric samples with reserved spatial groups.

No registry writes, deserialization or provider access. Historical exploration
already used these source data; holdout is disjoint for this new fitted version,
not newly acquired field evidence. No production accuracy threshold is invented.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import sklearn
from scipy.spatial import cKDTree
from sklearn.ensemble import ExtraTreesRegressor, GradientBoostingRegressor, RandomForestRegressor
from sklearn.model_selection import GroupKFold, GroupShuffleSplit

from app.api.routes.admin import _compute_uploaded_model_evaluation
from app.inference.safe_ensemble import predict_ensemble
from app.services.carbon_saved_models import tree_string, PREDICTOR_CONTRACT, PREPROCESSING_VERSION
from app.services.model_release_manifest import canonical_json_bytes, evaluation_report
from scripts.audit_model_recovery import dump, digest
from scripts.train_carbon_reference_models import metrics


def estimators():
    return {"random_forest": RandomForestRegressor(n_estimators=80, max_depth=12, min_samples_leaf=4, random_state=42, n_jobs=2),
        "extra_trees": ExtraTreesRegressor(n_estimators=80, max_depth=12, min_samples_leaf=4, random_state=42, n_jobs=2),
        "gradient_boosting": GradientBoostingRegressor(n_estimators=80, max_depth=3, min_samples_leaf=5, learning_rate=0.05, random_state=42)}


def main():
    root = Path("var/model_recovery")
    old = json.loads((root / "registry.json").read_text(encoding="utf-8"))
    results = []
    for key in ("CTREES_AGB_100M", "ESA_CCI_BIOMASS_V7_COG", "GEDI_L4D"):
        reference = next(row for row in old if (row.get("metadata_json") or {}).get("target_dataset_key") == key
                         and (row.get("metadata_json") or {}).get("method") == "saved_reference_ensemble")
        meta = reference["metadata_json"]
        year, names = meta["reference_year"], reference["feature_names"]
        source = Path("var/training_runs/carbon_reference_20261009") / f"{key}_{year}.csv"
        frame = pd.read_csv(source).replace([-999999, np.inf, -np.inf], np.nan).dropna(subset=names + [key, "longitude", "latitude"])
        frame = frame.drop_duplicates(["longitude", "latitude"]).reset_index(drop=True)
        groups = (np.floor(frame.longitude.to_numpy()/0.1).astype(int)*10000 + np.floor(frame.latitude.to_numpy()/0.1).astype(int))
        x, y = frame[names].to_numpy(), frame[key].to_numpy()
        train, holdout = next(GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=42).split(x, y, groups))
        # Approximate local metric coordinates, suitable for this bounded Java
        # bbox; record the approximation and distance policy with the report.
        xy = np.column_stack([frame.longitude.to_numpy()*111320*np.cos(np.deg2rad(frame.latitude.mean())),
                              frame.latitude.to_numpy()*111320])
        buffer_m = 2 * meta["sample_scale_m"]
        distances = cKDTree(xy[holdout]).query(xy[train])[0]
        train = train[distances > buffer_m]
        if len(set(groups[train])) < 5 or len(set(groups[holdout])) < 5 or len(train) < 60 or len(holdout) < 20:
            raise ValueError("Insufficient groups after reserved holdout and buffer")
        comparison, fitted = {}, estimators()
        for name, model in fitted.items():
            pred = np.full(len(train), np.nan)
            for fit, valid in GroupKFold(n_splits=3).split(x[train], y[train], groups[train]):
                # Also buffer inner folds, avoiding overlap with validation pixels.
                keep = cKDTree(xy[train[valid]]).query(xy[train[fit]])[0] > buffer_m
                fit = fit[keep]
                model.fit(x[train[fit]], y[train[fit]])
                pred[valid] = np.maximum(0, model.predict(x[train[valid]]))
            comparison[name] = metrics(y[train], pred)
        winner = max(comparison, key=lambda name: comparison[name]["r2"])
        model = fitted[winner].fit(x[train], y[train])
        trees = model.estimators_.ravel() if winner == "gradient_boosting" else model.estimators_
        artifact = {"algorithm": winner, "trees": [tree_string(tree, names) for tree in trees]}
        if winner == "gradient_boosting":
            artifact.update(initial_prediction=float(model.init_.constant_[0, 0]), learning_rate=model.learning_rate)
        raw = canonical_json_bytes(artifact)
        sha = hashlib.sha256(raw).hexdigest()
        name = f"reference_{key.lower()}_{year}_{winner}_java_recovery_{sha[:8]}"
        folder = root / "new_builds" / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{name}_{sha[:16]}.ensemble.json"
        path.write_bytes(raw)
        parity = float(np.max(np.abs(predict_ensemble(raw, names, x) - np.maximum(0, model.predict(x)))))
        if parity > 1e-4:
            raise ValueError("New export differs from its source estimator")
        hold = frame.iloc[holdout][names].copy()
        hold["observed"] = y[holdout]
        hold["group_id"] = [str(g) for g in groups[holdout]]
        hold_raw = hold.to_csv(index=False, lineterminator="\n").encode()
        (folder / "holdout.csv").write_bytes(hold_raw)
        training_group_ids = sorted({str(g) for g in groups[train]})
        dump(folder / "training_groups.json", training_group_ids)
        frame.iloc[train].to_csv(folder / "training.csv", index=False)
        _, hold_metrics, evidence = _compute_uploaded_model_evaluation(hold_raw, path, names, "observed", "group_id",
            set(training_group_ids), "carbon", "gee_saved_ensemble")
        evidence.update(split_method="spatial_holdout", target_unit=meta["target_unit"],
            target_unit_status="declared_by_evaluator_not_independently_verified", dataset_source=f"retained:{source.name}")
        evaluation = SimpleNamespace(dataset_sha256=hashlib.sha256(hold_raw).hexdigest(), manifest=evidence, metrics=hold_metrics)
        report = evaluation_report(SimpleNamespace(artifact_sha256=sha), evaluation)
        (folder / "evaluation_report.json").write_bytes(canonical_json_bytes(report))
        contract = {"provider": "builtin_gee", "preprocessing_version": PREPROCESSING_VERSION,
            "predictors": PREDICTOR_CONTRACT, "feature_names": names, "training_bbox": meta["training_bbox"],
            "reference_year": year, "analysis_years": [], "sample_scale_m": meta["sample_scale_m"],
            "feature_grid": {"crs": "EPSG:4326", "scale_m": meta["sample_scale_m"], "resampling": "nearest"},
            "target_pool": meta["target_pool"], "target_unit": meta["target_unit"], "output_transform": "max(0,prediction)"}
        toolchain = {"python": sys.version.split()[0], "sklearn": sklearn.__version__, "numpy": np.__version__}
        metadata = {**meta, "model_name": name, "format": "gee_saved_ensemble", "artifact_sha256": sha,
            "frozen_ensemble_file": path.name, "n_samples": len(train), "validation_samples": len(holdout),
            "validation_type": "buffered_spatial_reserved_holdout", "validation_metrics": hold_metrics,
            "inference_contract": contract, "toolchain": toolchain, "preliminary": True,
            "trained_at": datetime.now(UTC).isoformat(), "candidate_metrics": comparison,
            "local_export_parity_max_error": parity, "live_gee_parity_status": "not_verified",
            "training_manifest": {"source_sha256": digest(source), "training_csv_sha256": digest(folder / "training.csv"),
                "seed": 42, "grouping": "0.1-degree blocks", "buffer_m": buffer_m,
                "selection": "3-fold buffered spatial CV on training partition only"},
            "recovery_status": "new_unsigned_build_requires_live_feature_parity_and_independent_review"}
        metadata.pop("frozen_gee_parity_max_error", None)
        dump(folder / "metadata.json", metadata)
        dump(folder / "training_data.json", [{"id": f"{name}/training.csv", "sha256": digest(folder / "training.csv"),
                                             "source_data_sha256": digest(source)}])
        manifest_draft = {"schema_version": 2, "key_id": None, "artifact_sha256": sha,
            "model": {"name": name, "version": "2.0-recovery", "model_type": "carbon", "algorithm": winner,
                      "format": "gee_saved_ensemble", "feature_names": names},
            "inference_contract": contract, "target": meta["target_pool"],
            "scope": {"geographic": json.dumps(meta["training_bbox"]), "temporal": "awaiting owner-approved years"},
            "training_data": json.loads((folder / "training_data.json").read_text()),
            "evaluation_report_sha256": hashlib.sha256(canonical_json_bytes(report)).hexdigest(),
            "evaluation_dataset_sha256": evaluation.dataset_sha256, "toolchain": toolchain,
            "build": {"id": f"local-recovery-{sha[:16]}", "code_revision": f"working-tree-sha256:{digest(Path(__file__))}"}}
        dump(folder / "manifest.incomplete-draft.json", manifest_draft)
        hold_predictions = predict_ensemble(raw, names, hold[names].to_numpy())
        hold.assign(prediction=hold_predictions).to_csv(folder / "holdout_predictions.csv", index=False)
        status = {"name": name, "algorithm": winner, "artifact_sha256": sha, "source_sha256": digest(source),
            "selection": "highest inner training-only spatial CV R2; no production accuracy threshold", "inner_cv": comparison,
            "training_count": len(train), "holdout_count": len(holdout), "buffer_m": buffer_m,
            "buffer_distance": "equirectangular local approximation; twice extraction support",
            "holdout_metrics": hold_metrics, "parity_max_abs_error": parity,
            "evaluation_report_sha256": hashlib.sha256(canonical_json_bytes(report)).hexdigest(),
            "status": "unsigned_review_candidate_not_active", "limitations": [
                "historical dataset explored before this recovery; not newly acquired validation",
                "raster agreement, not independent field accuracy", "no temporal validation",
                "no live provider or extraction-grid parity", "release owner must approve analysis_years",
                "no trusted signature or independent human approval"]}
        dump(folder / "model_card.json", status)
        results.append(status)
        print(json.dumps({"name": name, "holdout_r2": hold_metrics["r2"], "parity": parity}), flush=True)
    dump(root / "new_builds.json", results)


if __name__ == "__main__":
    main()
