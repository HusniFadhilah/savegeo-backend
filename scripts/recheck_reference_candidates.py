"""Reproduce documented reference CV from retained numeric CSVs, never pickle.

OOF models differ from the final fitted artifact. This report must NOT be used
as an independent holdout evaluation of that final artifact for activation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesRegressor, GradientBoostingRegressor, RandomForestRegressor
from sklearn.model_selection import GroupKFold

from app.inference.safe_ensemble import predict_ensemble
from scripts.audit_model_recovery import dump, digest
from scripts.train_carbon_reference_models import metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recovery", type=Path, default=Path("var/model_recovery"))
    parser.add_argument("--samples", type=Path, default=Path("var/training_runs/carbon_reference_20261009"))
    parser.add_argument("--label", default="", help="Retain separate reports for different toolchains")
    args = parser.parse_args()
    if args.label and not args.label.replace("-", "").isalnum():
        raise ValueError("Label must be alphanumeric")
    suffix = f".{args.label}" if args.label else ""
    import sklearn
    reports = []
    for bundle in sorted((args.recovery / "candidates").iterdir()):
        meta = json.loads((bundle / "metadata.json").read_text(encoding="utf-8"))
        key, year = meta["target_dataset_key"], meta["reference_year"]
        source = args.samples / f"{key}_{year}.csv"
        frame = pd.read_csv(source).replace(-999999, np.nan)
        names = meta["feature_names"]
        frame = frame.dropna(subset=names + [key, "longitude", "latitude"])
        x, y = frame[names].to_numpy(), frame[key].to_numpy()
        gx, gy = np.floor(frame.longitude.to_numpy()/0.1).astype(int), np.floor(frame.latitude.to_numpy()/0.1).astype(int)
        groups = gx * 10000 + gy
        algorithm = json.loads((bundle / "artifact.ensemble.json").read_text())["algorithm"]
        if algorithm == "gradient_boosting":
            estimator = GradientBoostingRegressor(n_estimators=80, max_depth=3, min_samples_leaf=5, learning_rate=0.05, random_state=42)
        else:
            cls = ExtraTreesRegressor if algorithm == "extra_trees" else RandomForestRegressor
            estimator = cls(n_estimators=80, max_depth=12, min_samples_leaf=4, random_state=42, n_jobs=2)
        predicted = np.full(len(y), np.nan)
        fold_ids = np.zeros(len(y), dtype=int)
        per_fold = []
        for fold, (train, valid) in enumerate(GroupKFold(n_splits=3).split(x, y, groups), 1):
            assert not set(groups[train]) & set(groups[valid])
            estimator.fit(x[train], y[train])
            predicted[valid] = np.maximum(0, estimator.predict(x[valid]))
            fold_ids[valid] = fold
            per_fold.append({"fold": fold, "train": len(train), "validation": len(valid), **metrics(y[valid], predicted[valid])})
        estimator.fit(x, y)
        frozen = predict_ensemble((bundle / "artifact.ensemble.json").read_bytes(), names, x)
        error = float(np.max(np.abs(frozen - np.maximum(0, estimator.predict(x)))))
        actual = metrics(y, predicted)
        original = meta.get("validation_metrics") or {}
        record = {"name": bundle.name, "dataset": key, "source_sha256": digest(source),
            "toolchain": {"python": sys.version.split()[0], "sklearn": sklearn.__version__, "numpy": np.__version__},
            "artifact_sha256": hashlib.sha256((bundle / "artifact.ensemble.json").read_bytes()).hexdigest(),
            "feature_names": names, "sample_count": len(y), "group_count": len(set(groups)),
            "duplicate_coordinates": int(frame.duplicated(["longitude", "latitude"]).sum()),
            "historically_reported_metrics": original, "recomputed_oof_metrics": actual,
            "metric_deltas": {k: actual[k] - original[k] for k in actual if isinstance(original.get(k), (float, int))},
            "folds": per_fold, "reconstructed_estimator_vs_frozen_max_abs_error": error,
            "parity_pass_at_1e_4": error <= 1e-4,
            "tolerance_note": "1e-4 Mg C/ha matches the existing training export parity policy; no accuracy threshold implied",
            "limitations": ["OOF validates refitted fold estimators, not independence of final artifact",
                "all these samples train the final estimator; no new final-artifact holdout",
                "algorithm selection used the same CV; no nested model selection test",
                "unbuffered 0.1-degree blocks; neighboring blocks may remain correlated",
                "raster agreement only; no field or temporal accuracy attestation",
                "live provider feature/grid parity remains unverified"]}
        dump(bundle / f"reproduction{suffix}.json", record)
        pd.DataFrame({"observed": y, "prediction_oof": predicted, "spatial_group": groups, "fold": fold_ids}).to_csv(bundle / f"oof_predictions{suffix}.csv", index=False)
        reports.append(record)
        print(json.dumps({"name": bundle.name, "r2_oof": actual["r2"], "parity_max_error": error}), flush=True)
    dump(args.recovery / f"recomputed_reference_cv{suffix}.json", reports)


if __name__ == "__main__":
    main()
