"""Copy one independently approved signed model from staging into the release store.

Run as an operator from an environment with the database and MODEL_DIR available.
The script does not activate or default a model; those remain separate API actions.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from app.core.config import get_settings
from app.db.models.admin_user import AdminUser
from app.db.models.audit_log import AuditLog
from app.db.models.uploaded_model import UploadedModel
from app.db.session import SessionLocal
from app.services.model_lifecycle import artifact_path, has_current_approval, latest_evaluation
from app.services.model_release_manifest import verify_registered_model_release
from app.core.security import admin_has_permission


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _write_release_sidecar(path: Path, value: dict) -> None:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
            raise ValueError(f"Conflicting immutable release sidecar exists: {path.name}")
        return
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.partial")
    try:
        temporary.write_bytes(raw)
        with temporary.open("rb+") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def promote(model_id: int, operator_id: int) -> Path:
    settings = get_settings()
    release_root = settings.model_path.resolve()
    staging_root = settings.model_staging_path.resolve()
    with SessionLocal() as db:
        operator = db.get(AdminUser, operator_id)
        if operator is None or not operator.is_active or not admin_has_permission(operator, "model.approve"):
            raise ValueError("An active operator with model.approve permission is required")
        model = db.query(UploadedModel).filter_by(id=model_id).with_for_update().one_or_none()
        if model is None:
            raise ValueError("Model was not found")
        if model.lifecycle_state != "approved" or model.is_active or model.is_default:
            raise ValueError("Only an approved, inactive, non-default model can be promoted")
        if operator_id in {model.uploaded_by, model.imported_by, model.approved_by}:
            raise ValueError("Promoter must be independent from uploader, importer, and reviewer")
        if not verify_registered_model_release(model):
            raise ValueError("The trusted release manifest is missing, revoked, or no longer valid")
        evaluation = latest_evaluation(db, model)
        if operator_id == evaluation.evaluated_by:
            raise ValueError("Promoter must be independent from the evaluator")
        if not has_current_approval(db, model, evaluation):
            raise ValueError("Current evaluation and independent approval evidence are required")

        source = artifact_path(model).resolve()
        artifact_format = (model.metadata_json or {}).get("format")
        ensemble = artifact_format == "gee_saved_ensemble"
        if not source.is_relative_to(staging_root) or artifact_format not in {"onnx", "gee_saved_ensemble"}:
            raise ValueError("Only validated staged ONNX/ensemble artifacts can be promoted")
        if _sha256(source) != model.artifact_sha256:
            raise ValueError("Staged artifact SHA-256 no longer matches the reviewed version")

        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", model.name).strip("._-")[:180]
        if not safe_name:
            raise ValueError("Model name cannot be converted to a safe release filename")
        target = release_root / (source.name if ensemble else f"{safe_name}_{model.artifact_sha256[:16]}.onnx")
        if ensemble and model.artifact_sha256[:16] not in source.name:
            raise ValueError("Staged ensemble filename must contain its content hash")
        if target.exists():
            if target.is_symlink() or not target.is_file() or _sha256(target) != model.artifact_sha256:
                raise ValueError("A different artifact already occupies the immutable release filename")
        else:
            temporary = release_root / f".{safe_name}_{uuid.uuid4().hex}.partial"
            try:
                shutil.copyfile(source, temporary)
                with temporary.open("rb+") as stream:
                    os.fsync(stream.fileno())
                if _sha256(temporary) != model.artifact_sha256:
                    raise ValueError("Promoted artifact failed SHA-256 verification")
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)

        _write_release_sidecar(Path(f"{target}.metadata.json") if ensemble else target.with_suffix(".json"), {
            **(model.metadata_json or {}),
            "format": artifact_format,
            "artifact_sha256": model.artifact_sha256,
        })
        _write_release_sidecar(Path(f"{target}.manifest.json"), model.release_manifest)

        model.filepath = str(target.resolve())
        model.filename = target.name
        db.add(AuditLog(
            admin_user_id=operator_id,
            action="model.release.promote",
            resource_type="uploaded_model",
            resource_id=str(model.id),
            detail={
                "artifact_sha256": model.artifact_sha256,
                "release_manifest_sha256": model.release_manifest_sha256,
                "release_key_id": model.release_signing_key_id,
                "release_filename": target.name,
                "source_area": "model_staging",
            },
        ))
        db.commit()
        return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_id", type=int)
    parser.add_argument("--operator-id", type=int, required=True)
    args = parser.parse_args()
    path = promote(args.model_id, args.operator_id)
    print(f"Promoted approved artifact to {path.name}; lifecycle activation remains a separate API action.")


if __name__ == "__main__":
    main()
