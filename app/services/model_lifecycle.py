"""Shared, transactional lifecycle for uploaded executable models.

Evaluation values are computed from the submitted holdout rows. Dataset provenance
is recorded as uploader-declared evidence and is never presented as independently
verified field validation.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models.audit_log import AuditLog
from app.db.models.uploaded_model import UploadedModel, UploadedModelEvaluation, UploadedModelReview
from app.services import model_evaluation_storage
from app.services.model_release_manifest import verify_registered_model_release


def artifact_path(model: UploadedModel) -> Path:
    settings = get_settings()
    root = settings.model_path.resolve()
    staging_path = getattr(settings, "model_staging_path", settings.model_path)
    staging_root = staging_path.resolve()
    path = Path(model.filepath)
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise HTTPException(409, "Model artifact is not available for evaluation")
    resolved = path.resolve()
    metadata = model.metadata_json or {}
    artifact_format = metadata.get("format")
    supported = (
        artifact_format == "onnx" and resolved.suffix.lower() == ".onnx"
    ) or (
        artifact_format == "gee_saved_ensemble"
        and metadata.get("method") == "saved_reference_ensemble"
        and resolved.name == metadata.get("frozen_ensemble_file")
        and resolved.name.endswith(".ensemble.json")
    ) or (
        artifact_format == "gee_config_release"
        and metadata.get("method") == "gee_classifier_release"
        and resolved.suffix.lower() == ".json"
        and bool(metadata.get("model_key"))
    )
    if not (resolved.is_relative_to(root) or resolved.is_relative_to(staging_root)) or not resolved.is_file() or not supported:
        raise HTTPException(409, "Model artifact is not available for evaluation")
    if artifact_format == "gee_saved_ensemble" and resolved.stat().st_size > 32 * 1024 * 1024:
        raise HTTPException(409, "Ensemble artifact exceeds size limit")
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    if not model.artifact_sha256 or digest != model.artifact_sha256:
        raise HTTPException(409, "Model artifact changed; upload a new immutable version")
    if artifact_format == "gee_saved_ensemble":
        from app.inference.safe_ensemble import parse_ensemble
        try:
            artifact, _ = parse_ensemble(resolved.read_bytes(), model.feature_names or [])
            if artifact["algorithm"] != model.algorithm:
                raise ValueError("Ensemble algorithm disagrees with registry")
        except ValueError as exc:
            raise HTTPException(409, "Invalid or oversized ensemble artifact") from exc
    return resolved


def approval_digest(model: UploadedModel, evaluation: UploadedModelEvaluation) -> str:
    payload = {
        "model_id": model.id,
        "artifact_sha256": model.artifact_sha256,
        "release_manifest_sha256": getattr(model, "release_manifest_sha256", None),
        "release_signing_key_id": getattr(model, "release_signing_key_id", None),
        "release_signature_verified": getattr(model, "release_signature_verified", False),
        "model_context": {
            "name": model.name,
            "model_type": model.model_type,
            "algorithm": model.algorithm,
            "version": model.version,
            "feature_names": model.feature_names,
            "metrics": model.metrics,
            "metadata_json": model.metadata_json,
        },
        "evaluation_id": evaluation.id,
        "dataset_sha256": evaluation.dataset_sha256,
        "manifest": evaluation.manifest,
        "metrics": evaluation.metrics,
        "policy": "uploaded_model_review_v1",
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def latest_evaluation(db: Session, model: UploadedModel) -> UploadedModelEvaluation:
    evaluation = db.execute(
        select(UploadedModelEvaluation)
        .where(UploadedModelEvaluation.model_id == model.id)
        .order_by(UploadedModelEvaluation.created_at.desc(), UploadedModelEvaluation.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if evaluation is None or evaluation.artifact_sha256 != model.artifact_sha256:
        raise HTTPException(409, "A server-computed evaluation for this exact model version is required")
    release = getattr(model, "release_manifest", None) or {}
    if release.get("schema_version") in {1, 2}:
        from app.services.model_release_manifest import canonical_json_bytes, evaluation_report
        report_digest = hashlib.sha256(canonical_json_bytes(evaluation_report(model, evaluation))).hexdigest()
        if (release.get("evaluation_report_sha256") != report_digest
                or (release.get("schema_version") == 2 and release.get("evaluation_dataset_sha256") != evaluation.dataset_sha256)):
            raise HTTPException(409, "Signed release does not bind the current evaluation report and dataset")
    artifact_path(model)
    try:
        if not model_evaluation_storage.verify(evaluation.id, evaluation.dataset_sha256, evaluation.dataset_storage_path):
            raise HTTPException(409, "Encrypted evaluation dataset is missing or does not match its checksum")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - absent/rotated encryption key blocks approval
        raise HTTPException(503, "Encrypted evaluation dataset could not be verified") from exc
    return evaluation


def has_current_approval(db: Session, model: UploadedModel, evaluation: UploadedModelEvaluation) -> bool:
    review_record = db.execute(
        select(UploadedModelReview)
        .where(UploadedModelReview.model_id == model.id,
               UploadedModelReview.artifact_sha256 == model.artifact_sha256,
               UploadedModelReview.evaluation_id == evaluation.id,
               UploadedModelReview.decision == "approved")
        .order_by(UploadedModelReview.created_at.desc(), UploadedModelReview.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return bool(
        review_record
        and verify_registered_model_release(model)
        and review_record.reviewer_id == model.approved_by
        and model.approved_by is not None
        and model.approved_by != model.uploaded_by
        and model.approved_by != model.imported_by
        and model.approved_by != evaluation.evaluated_by
        and model.approval_digest == approval_digest(model, evaluation)
    )


def request_review(db: Session, model: UploadedModel, actor_id: int) -> None:
    locked = db.execute(select(UploadedModel).where(UploadedModel.id == model.id).with_for_update()
                        .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None:
        raise HTTPException(404, "Model not found")
    if locked.lifecycle_state != "evaluated":
        raise HTTPException(409, "Only an evaluated model can be submitted for review")
    if not verify_registered_model_release(locked):
        raise HTTPException(409, "A trusted, currently valid signed release manifest is required before review")
    latest_evaluation(db, locked)
    locked.lifecycle_state = "review_pending"
    db.add(AuditLog(admin_user_id=actor_id, action="model.review.request", resource_type="uploaded_model",
                    resource_id=str(locked.id), detail={"artifact_sha256": locked.artifact_sha256}))
    db.commit()


def review(db: Session, model: UploadedModel, actor_id: int, decision: str, reason: str) -> UploadedModel:
    locked = db.execute(
        select(UploadedModel).where(UploadedModel.id == model.id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if locked is None:
        raise HTTPException(404, "Model not found")
    if locked.lifecycle_state != "review_pending":
        raise HTTPException(409, "Model is not awaiting review")
    evaluation = latest_evaluation(db, locked)
    if decision == "approved" and not verify_registered_model_release(locked):
        raise HTTPException(409, "A trusted, currently valid signed release manifest is required for approval")
    if actor_id in {locked.uploaded_by, locked.imported_by, evaluation.evaluated_by}:
        raise HTTPException(409, detail={"code": "separation_of_duties", "message": "Reviewer must be different from uploader, importer and evaluator"})
    if decision not in {"approved", "rejected"} or len(reason.strip()) < 10:
        raise HTTPException(422, "Choose approve/reject and provide a review note of at least 10 characters")

    now = dt.datetime.now(dt.UTC)
    digest = approval_digest(locked, evaluation)
    db.add(UploadedModelReview(model_id=locked.id, evaluation_id=evaluation.id,
        artifact_sha256=locked.artifact_sha256, decision=decision, reason=reason.strip(), reviewer_id=actor_id))
    locked.approved_by = actor_id if decision == "approved" else None
    locked.approved_at = now if decision == "approved" else None
    locked.approval_digest = digest if decision == "approved" else None
    locked.lifecycle_state = decision
    locked.is_active = False
    locked.is_default = False
    db.add(AuditLog(admin_user_id=actor_id, action=f"model.review.{decision}", resource_type="uploaded_model",
        resource_id=str(locked.id), detail={"evaluation_id": evaluation.id, "artifact_sha256": locked.artifact_sha256,
                                            "approval_digest": digest, "reason": reason.strip()}))
    db.commit()
    db.refresh(locked)
    return locked


def _lock_model_type(db: Session, model_type: str, scope: str | None = None) -> None:
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        key = int.from_bytes(hashlib.blake2b(f"{model_type}:{scope or '*'}".encode(), digest_size=8).digest(), "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _activation_scope(model: UploadedModel) -> str:
    metadata = model.metadata_json or {}
    artifact_format = metadata.get("format")
    if artifact_format == "gee_config_release":
        return f"gee_config_release:{metadata.get('model_key') or model.name}"
    if artifact_format == "gee_saved_ensemble":
        parts = (metadata.get("target_dataset") or metadata.get("target_dataset_key"), metadata.get("target_pool"),
                 metadata.get("reference_year"), metadata.get("region") or metadata.get("training_domain") or metadata.get("training_bbox"))
        scope = ":".join(str(part) for part in parts if part not in (None, ""))
        return f"gee_saved_ensemble:{scope or model.name}"
    # Individually named ONNX models may serve different targets concurrently;
    # the separate default pointer chooses the model for generic inference.
    return f"{artifact_format or 'unknown'}:{model.name}"


def _activation_scopes_overlap(first: UploadedModel, second: UploadedModel) -> bool:
    if _activation_scope(first) != _activation_scope(second):
        return False
    if (first.metadata_json or {}).get("format") != "gee_saved_ensemble":
        return True
    first_contract = (first.metadata_json or {}).get("inference_contract")
    second_contract = (second.metadata_json or {}).get("inference_contract")
    first_years = first_contract.get("analysis_years") if isinstance(first_contract, dict) else None
    second_years = second_contract.get("analysis_years") if isinstance(second_contract, dict) else None
    # An old or malformed record has unknown scope, so conservatively treat it
    # as overlapping. Valid releases have explicit integer years.
    if (not isinstance(first_years, list) or not first_years
            or not isinstance(second_years, list) or not second_years
            or any(type(year) is not int for year in first_years + second_years)):
        return True
    return bool(set(first_years) & set(second_years))


def activate(db: Session, model: UploadedModel, actor_id: int) -> UploadedModel:
    # Lock all activations of this model type. The scope comes from the locked
    # database row below, so a concurrent registry edit cannot make the advisory
    # lock key stale and admit two models into the same target scope.
    _lock_model_type(db, model.model_type)
    locked = db.execute(select(UploadedModel).where(UploadedModel.id == model.id).with_for_update()
                        .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None:
        raise HTTPException(404, "Model not found")
    if (locked.lifecycle_state != "approved" or locked.approved_by is None
            or locked.approved_by in {locked.uploaded_by, locked.imported_by}):
        raise HTTPException(409, "Independent approval of the current model version is required")
    evaluation = latest_evaluation(db, locked)
    verified_path = artifact_path(locked).resolve()
    release_root = get_settings().model_path.resolve()
    if not verified_path.is_relative_to(release_root):
        raise HTTPException(409, "Approved artifacts must be promoted to the read-only model release directory before activation")
    if not verify_registered_model_release(locked):
        raise HTTPException(409, "Trusted signed release manifest verification failed")
    if not has_current_approval(db, locked, evaluation):
        raise HTTPException(409, "Review evidence no longer matches this model version")
    if actor_id in {locked.uploaded_by, locked.imported_by, locked.approved_by, evaluation.evaluated_by}:
        raise HTTPException(409, detail={"code": "separation_of_duties", "message": "Uploader, importer or reviewer cannot activate this model"})

    siblings = db.execute(select(UploadedModel).where(UploadedModel.model_type == locked.model_type).with_for_update()).scalars().all()
    for sibling in siblings:
        if sibling.id != locked.id and sibling.lifecycle_state == "active" and _activation_scopes_overlap(sibling, locked):
            sibling.lifecycle_state, sibling.is_active, sibling.is_default = "approved", False, False
    locked.lifecycle_state, locked.is_active = "active", True
    locked.is_default = False
    db.add(AuditLog(admin_user_id=actor_id, action="model.activate", resource_type="uploaded_model",
        resource_id=str(locked.id), detail={"artifact_sha256": locked.artifact_sha256,
                                            "evaluation_id": evaluation.id, "approval_digest": locked.approval_digest}))
    db.commit()
    db.refresh(locked)
    return locked


def set_default(db: Session, model: UploadedModel, actor_id: int) -> UploadedModel:
    _lock_model_type(db, model.model_type)
    locked = db.execute(select(UploadedModel).where(UploadedModel.id == model.id).with_for_update()
                        .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None:
        raise HTTPException(404, "Model not found")
    if locked.lifecycle_state != "active" or not locked.is_active:
        raise HTTPException(409, "Only an approved active model can become the default")
    if (locked.metadata_json or {}).get("format") != "onnx":
        raise HTTPException(409, "Only general ONNX models can be selected as the registry default; pool-specific Earth Engine models are selected by their pool adapter.")
    if actor_id in {locked.uploaded_by, locked.imported_by, locked.approved_by}:
        raise HTTPException(409, detail={"code": "separation_of_duties", "message": "Uploader, importer or reviewer cannot set the model default"})
    evaluation = latest_evaluation(db, locked)
    if not has_current_approval(db, locked, evaluation):
        raise HTTPException(409, "Review evidence no longer matches this model version")
    db.execute(select(UploadedModel).where(UploadedModel.model_type == locked.model_type).with_for_update()).scalars().all()
    db.query(UploadedModel).filter(UploadedModel.model_type == locked.model_type).update(
        {UploadedModel.is_default: False}, synchronize_session=False)
    locked.is_default = True
    db.add(AuditLog(admin_user_id=actor_id, action="model.default", resource_type="uploaded_model",
        resource_id=str(locked.id), detail={"artifact_sha256": locked.artifact_sha256,
                                            "approval_digest": locked.approval_digest}))
    db.commit()
    db.refresh(locked)
    return locked


def archive(db: Session, model: UploadedModel, actor_id: int) -> None:
    _lock_model_type(db, model.model_type)
    locked = db.execute(select(UploadedModel).where(UploadedModel.id == model.id).with_for_update()
                        .execution_options(populate_existing=True)).scalar_one_or_none()
    if locked is None:
        raise HTTPException(404, "Model not found")
    locked.lifecycle_state, locked.is_active, locked.is_default = "archived", False, False
    db.add(AuditLog(admin_user_id=actor_id, action="model.archive", resource_type="uploaded_model",
        resource_id=str(locked.id), detail={"artifact_sha256": locked.artifact_sha256}))
    db.commit()
