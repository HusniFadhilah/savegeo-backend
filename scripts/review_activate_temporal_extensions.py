"""Record the user's delegated exploratory-2026 review and activate new versions.

The source-year releases remain untouched. This is explicitly not independent
human review and does not claim 2026 temporal or field accuracy.
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts.audit_model_recovery import digest, dump


def main():
    from app.core.config import get_settings
    from app.core.security import admin_has_permission
    from app.db.models.admin_user import AdminUser
    from app.db.models.audit_log import AuditLog
    from app.db.models.uploaded_model import UploadedModel
    from app.db.session import SessionLocal
    from app.services.model_lifecycle import activate, has_current_approval, latest_evaluation, review
    from scripts.promote_approved_model import promote

    settings = get_settings()
    if settings.app_env != "development":
        raise ValueError("Only local development registry may be changed")
    root = Path("var/model_recovery")
    packet_root = root / "temporal_extensions"
    prepared = json.loads((packet_root / "prepared.json").read_text(encoding="utf-8"))
    backup = json.loads((root / "backups/latest.json").read_text(encoding="utf-8"))
    if not backup.get("pg_restore_list_pass") or digest(Path(backup["path"])) != backup["sha256"]:
        raise ValueError("Inspected pre-release database backup required")
    assignment = json.loads((root / "actor_assignment.json").read_text(encoding="utf-8"))
    importer = assignment["importer"]
    evaluator = assignment["evaluator"]
    reviewer = assignment["reviewer"]
    operator = assignment["operator"]
    if len({importer["id"], evaluator["id"], reviewer["id"], operator["id"]}) != 4:
        raise ValueError("Four distinct assigned accounts are required")

    results = []
    for item in prepared:
        assessment_path = packet_root / item["name"] / "evidence" / "temporal_scope_assessment.json"
        assessment_sha = digest(assessment_path)
        if assessment_sha != item["assessment_sha256"]:
            raise ValueError("Temporal assessment changed after signing preparation")
        with SessionLocal() as db:
            if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Only loopback registry is permitted")
            actors = [db.get(AdminUser, role["id"]) for role in (importer, evaluator, reviewer, operator)]
            if any(not actor or not actor.is_active for actor in actors):
                raise ValueError("Every assigned account must remain active")
            if [actor.username for actor in actors] != [
                "UNDIP-LEN", "super_admin", "SavegeoGeospatial", "admin"
            ]:
                raise ValueError("Assigned account identity changed")
            if not admin_has_permission(actors[2], "model.approve") or not admin_has_permission(actors[3], "model.approve"):
                raise ValueError("Assigned reviewer and activation operator need approval permission")
            row = db.query(UploadedModel).filter_by(name=item["name"]).one()
            evaluation = latest_evaluation(db, row)
            if (row.artifact_sha256 != item["artifact_sha256"] or not row.release_signature_verified
                    or row.release_signing_key_id != item["key_id"] or evaluation is None
                    or evaluation.evaluated_by != evaluator["id"]):
                raise ValueError("Exact artifact, owner signature and assigned server evaluation are required")
            if len({row.imported_by, evaluation.evaluated_by, reviewer["id"], operator["id"]}) != 4:
                raise ValueError("Importer, evaluator, reviewer, and operator must be distinct accounts")
            model_id = row.id
            if row.lifecycle_state == "review_pending":
                metrics = evaluation.metrics or {}
                reason = (
                    "USER-DELEGATED AUTOMATED TECHNICAL REVIEW for exploratory 2026 temporal extrapolation; "
                    "the user explicitly requested that the existing models be allowed to estimate 2026. "
                    "The same assistant participated in preparing the candidates; this is not independent human review. "
                    f"APPROVED only for an exploratory 2026 estimate within the signed Java bbox, target/unit, and 300 m feature support. "
                    f"The model was calibrated to reference year {item['reference_year']}; source-year spatial holdout metrics "
                    f"(R2={metrics.get('r2')}, RMSE={metrics.get('rmse')}, MAE={metrics.get('mae')}) do not measure temporal-transfer accuracy. "
                    "No 2026 temporal or field validation is available in this release. The 2026 calendar-year predictor composite "
                    "is partial until year-end and provider ingestion completes. This decision does not authorize field inventory, "
                    "regulatory reporting, other years, or areas outside the signed bbox."
                )
                db.add(AuditLog(admin_user_id=reviewer["id"], action="model.review.temporal_extrapolation_delegated",
                    resource_type="uploaded_model", resource_id=str(model_id), detail={
                        "authorization": "user explicitly requested 2026 estimation",
                        "review_type": "user_delegated_automated_technical_review",
                        "independent_human_review": False, "same_assistant_participated_in_build": True,
                        "temporal_validation": "not_performed", "assessment_sha256": assessment_sha,
                        "backup_sha256": backup["sha256"], "execution_code_sha256": digest(Path(__file__))}))
                db.flush()
                review(db, row, reviewer["id"], "approved", reason)
            elif row.lifecycle_state not in {"approved", "active"}:
                raise ValueError("Unexpected model lifecycle state")
            if row.approved_by != reviewer["id"] or not has_current_approval(db, row, latest_evaluation(db, row)):
                raise ValueError("Current assigned delegated review is invalid")
            active = row.is_active and row.lifecycle_state == "active"
            already_promoted = Path(row.filepath).resolve().is_relative_to(settings.model_path.resolve())

        if not active:
            if not already_promoted:
                promote(model_id, operator["id"])
            with SessionLocal() as db:
                row = db.get(UploadedModel, model_id)
                db.add(AuditLog(admin_user_id=operator["id"], action="model.activation.temporal_extrapolation_delegated",
                    resource_type="uploaded_model", resource_id=str(model_id), detail={
                        "authorization": "user explicitly requested 2026 estimation",
                        "review_type": "user_delegated_automated_technical_review",
                        "temporal_validation": "not_performed", "assessment_sha256": assessment_sha,
                        "backup_sha256": backup["sha256"], "execution_code_sha256": digest(Path(__file__))}))
                activate(db, row, operator["id"])

        with SessionLocal() as db:
            row = db.get(UploadedModel, model_id)
            if (not row.is_active or row.lifecycle_state != "active"
                    or not has_current_approval(db, row, latest_evaluation(db, row))):
                raise ValueError("Activated exploratory release failed current approval verification")
            result = {
                "id": row.id, "name": row.name, "display_name": row.display_name,
                "version": row.version, "state": row.lifecycle_state, "active": row.is_active,
                "artifact_sha256": row.artifact_sha256, "reference_year": item["reference_year"],
                "analysis_years": row.metadata_json["inference_contract"]["analysis_years"],
                "reviewer_id": row.approved_by, "operator_id": operator["id"],
                "review_type": "user_delegated_automated_technical_review",
                "independent_human_review": False, "temporal_validation": "not_performed",
                "partial_year_composite": True,
            }
        results.append(result)
        dump(packet_root / "activation_results.json", results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
