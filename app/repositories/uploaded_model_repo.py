from __future__ import annotations

import json
import hashlib
import hmac
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.uploaded_model import UploadedModel
from app.services.model_release_manifest import (
    ManifestVerificationError,
    parse_manifest_bytes,
    verify_registered_model_release,
    verify_release_manifest,
)

ALLOWED_MODEL_EXTS = {".onnx"}


def infer_model_type_from_name(filename: str) -> str:
    name = filename.lower()
    if "carbon" in name:
        return "carbon"
    if "vegetation" in name or "veg" in name:
        return "vegetation"
    if "landcover" in name or "land_cover" in name:
        return "landcover"
    return "carbon"


def _safe_json_load_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - malformed/missing legacy registry file: treat as empty, not a crash
        return {}


def _verified_database_artifact(model: UploadedModel, path: Path) -> bool:
    expected = model.artifact_sha256
    if not isinstance(expected, str) or len(expected) != 64 or path.stat().st_size > 128 * 1024 * 1024:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return hmac.compare_digest(digest.hexdigest(), expected)


def _has_current_review(db: Session, model: UploadedModel) -> bool:
    if model.approved_by is None or not model.approval_digest or not model.artifact_sha256:
        return False
    from app.db.models.uploaded_model import UploadedModelEvaluation
    from app.services import model_evaluation_storage
    from app.services.model_lifecycle import has_current_approval

    try:
        evaluation = db.query(UploadedModelEvaluation).filter_by(model_id=model.id).order_by(
            UploadedModelEvaluation.created_at.desc(), UploadedModelEvaluation.id.desc()).first()
        return bool(
            evaluation
            and evaluation.artifact_sha256 == model.artifact_sha256
            and model_evaluation_storage.verify(
                evaluation.id, evaluation.dataset_sha256, evaluation.dataset_storage_path
            )
            and has_current_approval(db, model, evaluation)
        )
    except Exception:  # noqa: BLE001 - unavailable/invalid evaluation evidence blocks inference
        return False


def get_active_model_path(db: Session, model_type: str, model_name: str | None = None) -> str | None:
    """Resolve which model file to load for inference.

    Only DB-registered active artifacts may be executed. A bare filename must
    not bypass the upload review and activation process.
    """
    settings = get_settings()
    root = settings.model_path.resolve()

    def safe_model_file(path: Path) -> str | None:
        if path.is_symlink():
            return None
        resolved = path.resolve()
        if resolved.is_relative_to(root) and resolved.is_file() and resolved.suffix.lower() in ALLOWED_MODEL_EXTS:
            return str(resolved)
        return None

    if model_name:
        m = db.query(UploadedModel).filter_by(
            name=model_name, model_type=model_type, is_active=True, lifecycle_state="active"
        ).first()
    else:
        m = db.query(UploadedModel).filter_by(
            model_type=model_type, is_default=True, is_active=True, lifecycle_state="active"
        ).first()

    if m:
        if not _has_current_review(db, m):
            return None
        if not verify_registered_model_release(m):
            return None
        registered_path = Path(m.filepath)
        safe_path = safe_model_file(registered_path)
        if safe_path and _verified_database_artifact(m, Path(safe_path)):
            return safe_path

        # Database rows created on Windows or by the legacy app can contain
        # an absolute path that does not exist inside the Linux production
        # container. The filename is the portable identity of the artifact;
        # resolve it from the mounted production model directory as a fallback.
        portable_path = settings.model_path / m.filename
        safe_path = safe_model_file(portable_path)
        if safe_path and _verified_database_artifact(m, Path(safe_path)):
            return safe_path

    return None


def import_legacy_models(db: Session, saved_models_dir: str, actor_id: int | None = None) -> dict:
    """Scan a legacy `saved_models/` directory for model files not yet in the DB and
    register them with `is_legacy=True`. Skips ArcGIS Living Atlas models (those are
    served directly from the registry, not via UploadedModel).
    """
    saved_dir = Path(saved_models_dir)
    if not saved_dir.exists():
        return {"imported": 0, "updated": 0, "skipped": 0, "errors": []}

    imported = 0
    updated = 0
    skipped = 0
    errors: list[dict] = []
    from app.db.models.audit_log import AuditLog
    from app.inference.safe_model import validate_onnx

    for model_file in saved_dir.iterdir():
        if model_file.suffix.lower() not in ALLOWED_MODEL_EXTS:
            continue
        if model_file.is_symlink() or not model_file.resolve().is_relative_to(saved_dir.resolve()):
            skipped += 1
            continue
        try:
            model_name = model_file.stem
            metadata = {**_safe_json_load_file(model_file.with_suffix(".json")), "format": "onnx"}
            if metadata.get("training_source") == "arcgis_living_atlas":
                skipped += 1
                continue

            model_type = infer_model_type_from_name(model_file.name)
            metrics = {
                "train_metrics": metadata.get("train_metrics", {}),
                "cv_metrics": metadata.get("cv_metrics", {}),
                "n_samples": metadata.get("n_samples"),
                "n_features": metadata.get("n_features"),
                "trained_at": metadata.get("trained_at"),
                "scaled_features": metadata.get("scaled_features"),
            }
            if model_file.stat().st_size > 128 * 1024 * 1024:
                raise ValueError("ONNX artifact exceeds the 128 MiB limit")
            raw_artifact = model_file.read_bytes()
            validate_onnx(raw_artifact)
            digest = hashlib.sha256(raw_artifact).hexdigest()
            if metadata.get("artifact_sha256") != digest:
                raise ValueError("Model export integrity does not match its metadata")

            release_manifest = None
            release_manifest_digest = None
            release_key_id = None
            release_verified = False
            release_error = None
            manifest_path = Path(f"{model_file}.manifest.json")
            if manifest_path.is_file() and not manifest_path.is_symlink():
                try:
                    release_manifest = parse_manifest_bytes(manifest_path.read_bytes())
                    manifest_model = release_manifest.get("model") or {}
                    verification = verify_release_manifest(
                        release_manifest,
                        artifact_sha256=digest,
                        expected_model={"name": None, "version": metadata.get("version"),
                            "model_type": None, "algorithm": metadata.get("algorithm"), "format": "onnx",
                            "feature_names": metadata.get("feature_names")},
                    )
                    model_name = manifest_model["name"]
                    model_type = manifest_model["model_type"]
                    metadata["algorithm"] = manifest_model["algorithm"]
                    metadata["version"] = manifest_model["version"]
                    metadata["feature_names"] = manifest_model["feature_names"]
                    release_manifest_digest = verification.manifest_sha256
                    release_key_id = verification.key_id
                    release_verified = True
                    metadata["release_target"] = release_manifest["target"]
                    metadata["release_scope"] = release_manifest["scope"]
                except (ManifestVerificationError, OSError, ValueError) as exc:
                    release_error = str(exc)

            # A colocated hash sidecar alone is not a trusted release statement.
            metadata["provenance_status"] = (
                "signed_release_manifest_verified" if release_verified
                else "local_sidecar_sha256_only_untrusted"
            )
            if release_error:
                metadata["release_manifest_error"] = release_error[:300]
            file_size_kb = round(model_file.stat().st_size / 1024, 2)

            existing = db.query(UploadedModel).filter_by(name=model_name).first()
            if existing is not None:
                effective_importer = actor_id if actor_id is not None else existing.imported_by
                old_context = (existing.artifact_sha256, existing.model_type, existing.algorithm,
                               existing.version, existing.feature_names, existing.metrics, existing.metadata_json,
                               existing.imported_by, existing.release_manifest_sha256,
                               existing.release_signing_key_id, existing.release_signature_verified,
                               existing.release_manifest)
                new_algorithm = metadata.get("algorithm") or (release_manifest or {}).get("model", {}).get("algorithm") or existing.algorithm
                new_version = metadata.get("version") or (release_manifest or {}).get("model", {}).get("version") or existing.version
                new_features = metadata.get("feature_names", (release_manifest or {}).get("model", {}).get("feature_names", existing.feature_names or []))
                new_context = (digest, model_type, new_algorithm, new_version, new_features, metrics, metadata,
                               effective_importer, release_manifest_digest, release_key_id,
                               release_verified, release_manifest)
                if old_context != new_context:
                    existing.is_active, existing.is_default = False, False
                    existing.lifecycle_state = "experimental"
                    existing.approved_by = existing.approved_at = existing.approval_digest = None
                existing.artifact_sha256 = digest
                existing.display_name = existing.display_name or model_name
                existing.model_type = model_type
                existing.algorithm = new_algorithm
                existing.filename = model_file.name
                existing.filepath = str(model_file.resolve())
                existing.file_size_kb = file_size_kb
                existing.version = new_version
                existing.metrics = metrics
                existing.feature_names = new_features
                existing.metadata_json = metadata
                existing.is_legacy = True
                existing.imported_by = effective_importer
                existing.release_manifest_sha256 = release_manifest_digest
                existing.release_signing_key_id = release_key_id
                existing.release_signature_verified = release_verified
                existing.release_manifest = release_manifest
                db.add(AuditLog(admin_user_id=actor_id, action="model.import", resource_type="uploaded_model",
                    resource_id=str(existing.id), detail={"artifact_sha256": digest,
                    "lifecycle_state": existing.lifecycle_state, "provenance_status": metadata["provenance_status"],
                    "release_manifest_sha256": release_manifest_digest, "release_key_id": release_key_id,
                    "release_signature_verified": release_verified, "reason": release_error}))
                updated += 1
                continue

            db.add(
                UploadedModel(
                    name=model_name,
                    display_name=model_name,
                    model_type=model_type,
                    algorithm=metadata.get("algorithm"),
                    filename=model_file.name,
                    filepath=str(model_file.resolve()),
                    file_size_kb=file_size_kb,
                    is_default=False,
                    is_active=False,
                    is_legacy=True,
                    lifecycle_state="experimental",
                    description=f"Imported from legacy saved_models: {model_file.name}",
                    version=metadata.get("version"),
                    metrics=metrics,
                    feature_names=metadata.get("feature_names", []),
                    metadata_json=metadata or None,
                    artifact_sha256=digest,
                    release_manifest_sha256=release_manifest_digest,
                    release_signing_key_id=release_key_id,
                    release_signature_verified=release_verified,
                    release_manifest=release_manifest,
                    uploaded_by=None,
                    imported_by=actor_id,
                )
            )
            db.flush()
            imported_row = db.query(UploadedModel).filter_by(name=model_name).first()
            db.add(AuditLog(admin_user_id=actor_id, action="model.import", resource_type="uploaded_model",
                resource_id=str(imported_row.id) if imported_row else None,
                detail={"artifact_sha256": digest, "lifecycle_state": "experimental",
                        "provenance_status": metadata["provenance_status"],
                        "release_manifest_sha256": release_manifest_digest, "release_key_id": release_key_id,
                        "release_signature_verified": release_verified, "reason": release_error}))
            imported += 1
        except Exception as e:  # noqa: BLE001 - collect per-file errors, keep importing the rest
            errors.append({"file": str(model_file), "error": str(e)})

    db.commit()
    return {"imported": imported, "updated": updated, "skipped": skipped, "errors": errors}
