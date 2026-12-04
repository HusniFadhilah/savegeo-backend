"""Import frozen candidates as inactive experiments without changing their weights."""
import argparse
import hashlib
import json
from pathlib import Path

from app.core.config import get_settings
from app.db.models.audit_log import AuditLog
from app.db.models.uploaded_model import UploadedModel
from app.db.session import SessionLocal


def register_inactive(root: Path, expected: dict[str, str]) -> list[str]:
    prepared = []
    output = get_settings().model_path.resolve()
    output.mkdir(parents=True, exist_ok=True)
    for name, checksum in expected.items():
        meta = json.loads((root / f"{name}.json").read_text())
        source = (root / meta["frozen_ensemble_file"]).resolve()
        if source.parent != root.resolve() or source.name != f"{name}.ensemble.json":
            raise ValueError("Candidate artifact path is invalid")
        content = source.read_bytes()
        if hashlib.sha256(content).hexdigest() != checksum or meta["artifact_sha256"] != checksum:
            raise ValueError("Reviewed artifact checksum differs")
        if meta["training_domain"] != "indonesia" or meta["method"] != "saved_reference_ensemble":
            raise ValueError("Unexpected model domain or method")
        if meta["validation_metrics"]["r2"] <= 0 or meta["frozen_gee_parity_max_error"] > 1e-4:
            raise ValueError("Candidate did not pass validation")
        prepared.append((name, meta, content, checksum))
    with SessionLocal() as db:
        for name, meta, content, checksum in prepared:
            artifact = output / f"{name}.ensemble.json"
            sidecar = output / f"{name}.json"
            if artifact.exists() and hashlib.sha256(artifact.read_bytes()).hexdigest() != checksum:
                raise ValueError(f"Refusing to overwrite a different immutable candidate: {artifact.name}")
            meta = {**meta, "format": "gee_saved_ensemble", "artifact_sha256": checksum,
                    "provenance_status": "operator_checksum_not_signed"}
            if sidecar.exists() and sidecar.read_text(encoding="utf-8") != json.dumps(meta, indent=2):
                raise ValueError(f"Refusing to overwrite candidate metadata: {sidecar.name}")
            if not artifact.exists():
                temporary = artifact.with_suffix(".tmp")
                temporary.write_bytes(content)
                temporary.replace(artifact)
            if not sidecar.exists():
                sidecar.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            row = db.query(UploadedModel).filter_by(name=name).first()
            if row is None:
                row = UploadedModel(name=name, model_type="carbon")
                db.add(row)
            row.display_name = f"{meta['target_dataset_key']} · Indonesia · {meta['reference_year']} calibration"
            row.algorithm = json.loads(content)["algorithm"]
            row.filename = artifact.name
            row.filepath = str(artifact)
            row.file_size_kb = len(content) / 1024
            row.is_active = False
            row.is_default = False
            row.is_legacy = True
            row.lifecycle_state = "experimental"
            row.artifact_sha256 = checksum
            row.approved_by = row.approved_at = row.approval_digest = None
            row.version = "1.0"
            row.description = meta["description"]
            row.feature_names = meta["feature_names"]
            row.metadata_json = meta
            score = meta["validation_metrics"]
            row.metrics = {"cv_metrics": {"r2_mean": score["r2"], "rmse_mean": score["rmse"], "mae_mean": score["mae"]}, "n_samples": meta["n_samples"]}
            db.flush()
            db.add(AuditLog(admin_user_id=None, action="model.import", resource_type="uploaded_model",
                resource_id=str(row.id) if row.id else None,
                detail={"artifact_sha256": checksum, "lifecycle_state": "experimental",
                        "provenance_status": meta["provenance_status"], "source": "local_candidate_import"}))
        db.commit()
    return [name for name, _, _, _ in prepared]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--reviewed-checksums", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps({"imported_inactive": register_inactive(args.candidates, json.loads(args.reviewed_checksums.read_text()))}))
