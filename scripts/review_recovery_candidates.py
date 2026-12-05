"""User-delegated technical review; read-only model/data checks, no decisions in DB.

The same assistant participated in construction. This is explicitly not an
independent human assessment, even when later attributed to an assigned account.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.spatial import cKDTree
from sklearn.metrics.pairwise import haversine_distances
from sklearn.model_selection import GroupKFold, GroupShuffleSplit

from app.inference.safe_ensemble import predict_ensemble
from app.services.carbon_saved_models import tree_string, validate_serving_contract
from app.services.model_release_manifest import canonical_json_bytes
from scripts.audit_model_recovery import digest, dump
from scripts.build_recovery_candidates import estimators
from scripts.train_carbon_reference_models import metrics
from scripts.verify_recovery_release import main as verify_packets


def main():
    verify_packets()
    root = Path("var/model_recovery")
    results = []
    for card in json.loads((root / "new_builds.json").read_text()):
        packet = root / "release_packets" / card["name"]
        meta = json.loads((packet / "metadata.scope-proposed.json").read_text())
        contract = validate_serving_contract(meta)
        key, year, names = meta["target_dataset_key"], meta["reference_year"], meta["feature_names"]
        source = Path("var/training_runs/carbon_reference_20261009") / f"{key}_{year}.csv"
        if digest(source) != card["source_sha256"]:
            raise ValueError("Source data changed")
        frame = pd.read_csv(source).replace([-999999, np.inf, -np.inf], np.nan).dropna(subset=names + [key, "longitude", "latitude"])
        frame = frame.drop_duplicates(["longitude", "latitude"]).reset_index(drop=True)
        x, y = frame[names].to_numpy(), frame[key].to_numpy()
        groups = np.floor(frame.longitude.to_numpy()/0.1).astype(int)*10000 + np.floor(frame.latitude.to_numpy()/0.1).astype(int)
        train, hold = next(GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=42).split(x, y, groups))
        xy = np.column_stack([frame.longitude.to_numpy()*111320*np.cos(np.deg2rad(frame.latitude.mean())), frame.latitude.to_numpy()*111320])
        buffer = 2 * meta["sample_scale_m"]
        train = train[cKDTree(xy[hold]).query(xy[train])[0] > buffer]
        retained_train = pd.read_csv(packet / "evidence/training.csv")
        retained_hold = pd.read_csv(packet / "evidence/holdout.csv")
        np.testing.assert_allclose(retained_train[names+[key,"longitude","latitude"]], frame.iloc[train][names+[key,"longitude","latitude"]], atol=1e-10)
        np.testing.assert_allclose(retained_hold[names+["observed"]], frame.iloc[hold][names+[key]], atol=1e-10)
        if set(groups[train]) & set(groups[hold]):
            raise ValueError("Spatial groups overlap")
        distance = float(haversine_distances(np.deg2rad(frame.iloc[train][["latitude", "longitude"]]),
                                           np.deg2rad(frame.iloc[hold][["latitude", "longitude"]])).min()*6371008.8)
        approximate_distance = float(cKDTree(xy[hold]).query(xy[train])[0].min())
        # The published training policy explicitly uses a local equirectangular
        # 600m buffer. Reproduce that policy, and separately report geodesic
        # deviation instead of silently calling it an exact geodesic buffer.
        # Require separation of the nominal 300m square feature footprints too.
        if approximate_distance <= buffer or distance <= np.sqrt(2)*meta["sample_scale_m"]:
            raise ValueError("Published approximate buffer or feature-footprint separation failed")
        caveat = (f"One or more geodesic distances are below nominal {buffer}m; minimum {distance:.9f}m versus local approximation {approximate_distance:.9f}m. Published buffer is approximate, not geodesic. Accepted for reference-raster mapping: spatial groups remain disjoint and nominal feature footprints do not overlap."
                  if distance < buffer else None)
        comparisons, fitted = {}, estimators()
        for name, estimator in fitted.items():
            predicted = np.full(len(train), np.nan)
            for fit, valid in GroupKFold(n_splits=3).split(x[train], y[train], groups[train]):
                fit = fit[cKDTree(xy[train[valid]]).query(xy[train[fit]])[0] > buffer]
                estimator.fit(x[train[fit]], y[train[fit]])
                predicted[valid] = np.maximum(0, estimator.predict(x[train[valid]]))
            comparisons[name] = metrics(y[train], predicted)
            for metric in comparisons[name]:
                if not np.isclose(comparisons[name][metric], card["inner_cv"][name][metric], atol=1e-9, rtol=1e-9):
                    raise ValueError("Training-only selection scores do not reproduce")
        winner = max(comparisons, key=lambda name: comparisons[name]["r2"])
        if winner != card["algorithm"]:
            raise ValueError("Selection used different winning algorithm")
        model = fitted[winner].fit(x[train], y[train])
        trees = model.estimators_.ravel() if winner == "gradient_boosting" else model.estimators_
        artifact = {"algorithm": winner, "trees": [tree_string(tree, names) for tree in trees]}
        if winner == "gradient_boosting":
            artifact.update(initial_prediction=float(model.init_.constant_[0, 0]), learning_rate=model.learning_rate)
        if hashlib.sha256(canonical_json_bytes(artifact)).hexdigest() != card["artifact_sha256"]:
            raise ValueError("Refitted immutable artifact does not reproduce")
        prediction = predict_ensemble((packet / meta["frozen_ensemble_file"]).read_bytes(), names, x[hold])
        score = metrics(y[hold], prediction)
        baseline = float(np.sqrt(np.mean((y[hold]-y[train].mean())**2)))
        if not np.isfinite(prediction).all() or (prediction < 0).any() or score["rmse"] >= baseline:
            raise ValueError("Model is invalid or does not improve training-mean baseline")
        for metric in ("r2", "rmse", "mae"):
            if not np.isclose(score[metric], card["holdout_metrics"][metric], atol=1e-9, rtol=1e-9):
                raise ValueError("Held-out report differs")
        if contract["analysis_years"] != [year] or 2026 in contract["analysis_years"]:
            raise ValueError("Unsupported temporal scope")
        result = {"name": card["name"], "artifact_sha256": card["artifact_sha256"], "year": year,
                  "decision": "approve_for_scoped_reference_raster_estimation", "checks_pass": True,
                  "review_type": "user_delegated_automated_technical_review", "independent_human_review": False,
                  "same_assistant_participated_in_build": True, "created_at": datetime.now(UTC).isoformat(),
                  "artifact_refit_sha256_matches": True, "training_only_selection_reproduced": True,
                  "holdout_metrics": score, "baseline_rmse": baseline, "min_geodesic_train_holdout_m": distance,
                  "min_declared_approximate_distance_m": approximate_distance,
                  "buffer_method_review_caveat": caveat,
                  "acceptance_rationale": "Exact reproducibility, disjoint buffered spatial support, matching live features and GEE numeric parity, trusted signed source-year contract, and improvement over training-mean baseline support exploratory reference-raster mapping.",
                  "limits": ["Java bbox only", "source year only", "300m feature support", "Mg C/ha target, not dry biomass mass",
                             "reference-raster agreement, no field accuracy claim", "no 2026 or temporal transfer approval",
                             "historic data previously explored", "no independent human review or regulatory certification"]}
        results.append(result)
        dump(root / "delegated_technical_review.json", results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
