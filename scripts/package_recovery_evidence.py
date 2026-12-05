"""Assemble draft release inputs from the completed read-only inventory.

Missing approval years, key identity and final-artifact holdout remain empty;
the resulting manifest drafts intentionally cannot pass signature verification.
"""
import json
import shutil
from pathlib import Path

from scripts.audit_model_recovery import digest, dump
from app.services.carbon_saved_models import PREDICTOR_CONTRACT, PREPROCESSING_VERSION


def main():
    root = Path("var/model_recovery")
    pinned = {row["name"]: row for row in json.loads((root / "recomputed_reference_cv.pinned.json").read_text())}
    sources = Path("var/training_runs/carbon_reference_20261009")
    code_paths = [Path(p) for p in ["app/services/carbon_saved_models.py", "app/services/carbon_pool_service.py",
                                  "app/inference/safe_ensemble.py", "scripts/train_carbon_reference_models.py",
                                  "scripts/recheck_reference_candidates.py"]]
    dump(root / "recovery_code_snapshot.json", [{"path": str(p), "sha256": digest(p),
         "status": "current_recovery_code_not_proof_of_original_build"} for p in code_paths])
    results = []
    for folder in sorted((root / "candidates").iterdir()):
        meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
        row = pinned[folder.name]
        source = sources / f"{meta['target_dataset_key']}_{meta['reference_year']}.csv"
        samples = root / "retained_samples" / source.name
        samples.parent.mkdir(parents=True, exist_ok=True)
        if not samples.exists():
            shutil.copyfile(source, samples)
        if digest(samples) != row["source_sha256"]:
            raise ValueError("Retained sample copy checksum mismatch")
        contract = {"provider": "builtin_gee", "preprocessing_version": PREPROCESSING_VERSION,
            "predictors": PREDICTOR_CONTRACT, "feature_names": meta["feature_names"],
            "target_pool": meta["target_pool"], "target_unit": meta["target_unit"],
            "training_bbox": meta["training_bbox"], "reference_year": meta["reference_year"],
            "sample_scale_m": meta["sample_scale_m"], "analysis_years": [],
            "feature_grid": {"crs": "EPSG:4326", "scale_m": meta["sample_scale_m"], "resampling": "nearest"},
            "output_transform": "max(0,prediction)"}
        draft_name = f"{folder.name}-recovery-v2"
        draft_metadata = {**meta, "inference_contract": contract,
                          "toolchain": row["toolchain"], "recovery_status": "draft_contract_requires_provider_parity_and_owner_decision"}
        dump(folder / "metadata.recovery-template.json", draft_metadata)
        manifest = {"schema_version": 2, "key_id": None, "artifact_sha256": row["artifact_sha256"],
            "model": {"name": draft_name, "version": "2.0-recovery-draft", "format": "gee_saved_ensemble",
                      "model_type": "carbon", "algorithm": json.loads((folder / "artifact.ensemble.json").read_text())["algorithm"],
                      "feature_names": meta["feature_names"]},
            "target": meta["target_pool"], "scope": {"geographic": json.dumps(meta["training_bbox"]), "temporal": "awaiting owner decision"},
            "inference_contract": contract, "training_data": [{"id": str(samples), "sha256": digest(samples),
                "provenance": "retained_reference_csv_not_independent_holdout"}],
            "evaluation_report_sha256": None, "evaluation_dataset_sha256": None,
            "toolchain": row["toolchain"], "build": {"id": "unsigned-recovery-draft", "code_revision": None}}
        dump(folder / "manifest.incomplete-draft.json", manifest)
        result = {"name": folder.name, "decision": "review_evidence_only_not_release_ready",
            "parity_pass": row["parity_pass_at_1e_4"], "parity_max_abs_error": row["reconstructed_estimator_vs_frozen_max_abs_error"],
            "r2_oof": row["recomputed_oof_metrics"]["r2"], "rmse_oof": row["recomputed_oof_metrics"]["rmse"],
            "mae_oof": row["recomputed_oof_metrics"]["mae"], "bias_oof": row["recomputed_oof_metrics"]["bias"],
            "samples": row["sample_count"], "groups": row["group_count"], "unit": meta["target_unit"],
            "blocking": ["independent final-artifact holdout", "live provider and feature-grid parity", "owner-approved analysis years",
                         "trusted release key and signature", "independent review and promotion"] +
                        ([] if row["parity_pass_at_1e_4"] else ["reconstruction differs from frozen artifact; rebuild or trace original export"])}
        dump(folder / "release_readiness.json", result)
        results.append(result)
    dump(root / "release_readiness.json", results)
    print(json.dumps({"packages": len(results), "parity_passed": sum(r["parity_pass"] for r in results),
                      "release_ready": 0, "activated": 0}))


if __name__ == "__main__":
    main()
