"""Record explicitly delegated technical decisions, promote and activate locally.

Does not claim human independence. Checks real assigned account permissions and
normal lifecycle separation, retains review provenance in public limitations and
audit, and never expands signed geographic/year scope or changes trust keys.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.audit_model_recovery import digest, dump


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-delegated-review", action="store_true", required=True)
    args = parser.parse_args()
    if not args.user_delegated_review:
        raise ValueError("Explicit delegation required")
    from app.core.config import get_settings
    from app.core.security import admin_has_permission
    from app.db.session import SessionLocal
    from app.db.models.admin_user import AdminUser
    from app.db.models.audit_log import AuditLog
    from app.db.models.uploaded_model import UploadedModel
    from app.services.model_lifecycle import review, activate, latest_evaluation, has_current_approval
    from scripts.promote_approved_model import promote
    settings = get_settings()
    if settings.app_env != "development":
        raise ValueError("Only the authorized local development environment may be changed")
    root = Path("var/model_recovery")
    assignment = json.loads((root / "actor_assignment.json").read_text())
    reviewer_id, operator_id = assignment["reviewer"]["id"], assignment["operator"]["id"]
    backup = json.loads((root / "backups/latest.json").read_text())
    if not backup.get("pg_restore_list_pass") or digest(Path(backup["path"])) != backup["sha256"]:
        raise ValueError("Verified pre-release backup required")
    cards = json.loads((root / "new_builds.json").read_text())
    reports = json.loads((root / "delegated_technical_review.json").read_text())
    if {r["name"] for r in reports} != {c["name"] for c in cards} or len(reports) != 3:
        raise ValueError("Complete review of all three exact candidates is required")
    report_by_name = {r["name"]: r for r in reports}
    for card in cards:
        report = report_by_name[card["name"]]
        if (not report.get("checks_pass") or report["artifact_sha256"] != card["artifact_sha256"]
                or report["decision"] != "approve_for_scoped_reference_raster_estimation"
                or report.get("independent_human_review") is not False):
            raise ValueError("Missing, failed or misleading delegated review")
    snapshot_path = root / "pre_activation_registry_snapshot.json"
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Loopback DB only")
        for actor_id, username in ((reviewer_id, "SavegeoGeospatial"), (operator_id, "admin")):
            actor = db.get(AdminUser, actor_id)
            if not actor or not actor.is_active or actor.username != username or not admin_has_permission(actor, "model.approve"):
                raise ValueError("Assigned active model.approve account required")
        rows = db.query(UploadedModel).filter(UploadedModel.name.in_([c["name"] for c in cards])).all()
        if len(rows) != 3:
            raise ValueError("Three registered exact versions required")
        if not snapshot_path.exists():
            dump(snapshot_path, {"models": [r.to_dict(include_path=True) for r in rows], "backup_sha256": backup["sha256"],
                                 "review_type": "user_delegated_automated_technical_review", "independent_human_review": False})
    results = []
    for card in cards:
        assessment = report_by_name[card["name"]]
        with SessionLocal() as db:
            row = db.query(UploadedModel).filter_by(name=card["name"]).one()
            model_id = row.id
            if row.artifact_sha256 != card["artifact_sha256"]:
                raise ValueError("Registry artifact changed")
            evaluation = latest_evaluation(db, row)
            if len({row.imported_by, evaluation.evaluated_by, reviewer_id, operator_id}) != 4:
                raise ValueError("Four assigned accounts must be distinct")
            if row.lifecycle_state == "review_pending":
                metadata = dict(row.metadata_json)
                limitation = "Approved through user-delegated automated technical review; no independent human review, field accuracy validation, or temporal transfer approval."
                limits = metadata.get("limitations") or []
                limits = list(limits) if isinstance(limits, list) else [str(limits)]
                if limitation not in limits:
                    limits.append(limitation)
                if assessment.get("buffer_method_review_caveat"):
                    limits.append(assessment["buffer_method_review_caveat"])
                metadata.update(limitations=limits, review_governance={
                    "type": "user_delegated_automated_technical_review", "independent_human_review": False,
                    "same_assistant_participated_in_build": True, "reviewer_account": assignment["reviewer"]["username"],
                    "assessment_sha256": digest(root / "delegated_technical_review.json")})
                row.metadata_json = metadata
                reason = ("USER-DELEGATED AUTOMATED TECHNICAL REVIEW under SavegeoGeospatial; explicitly authorized by the user. "
                          "The same assistant participated in model construction; this is not independent human review. "
                          f"APPROVED only for source-year {assessment['year']} Java reference-raster carbon estimation (Mg C/ha, 300m support). "
                          f"Reproduced exact artifact and training-only selection; buffered spatial separation {assessment['min_geodesic_train_holdout_m']:.2f}m. "
                          f"Holdout R2={assessment['holdout_metrics']['r2']:.6f}, RMSE={assessment['holdout_metrics']['rmse']:.6f}; training-mean baseline RMSE={assessment['baseline_rmse']:.6f}. "
                          "Signed contract, retained evaluation, extraction evidence and GEE parity verified. "
                          "No approval for 2026, outside Java bbox, field-validated reporting or regulatory certification.")
                if assessment.get("buffer_method_review_caveat"):
                    reason += " Buffer review caveat: " + assessment["buffer_method_review_caveat"]
                db.add(AuditLog(admin_user_id=reviewer_id, action="model.review.delegated_authorization", resource_type="uploaded_model",
                    resource_id=str(model_id), detail={"authorization": "user explicitly requested examination, decision and activation using assigned accounts",
                        "execution_channel": "operator_cli", "independent_human_review": False,
                        "same_assistant_participated_in_build": True, "review_assessment_sha256": digest(root / "delegated_technical_review.json"),
                        "pre_activation_snapshot_sha256": digest(snapshot_path), "execution_code_sha256": digest(Path(__file__))}))
                # SessionLocal disables autoflush. Preserve pending provenance
                # before review() refreshes the locked model with populate_existing.
                db.flush()
                review(db, row, reviewer_id, "approved", reason)
            elif row.lifecycle_state not in {"approved", "active"}:
                raise ValueError("Unexpected lifecycle state")
            if row.approved_by != reviewer_id or not has_current_approval(db, row, latest_evaluation(db, row)):
                raise ValueError("Current assigned review does not match this version")
            active = row.is_active and row.lifecycle_state == "active"
            promoted = Path(row.filepath).resolve().is_relative_to(settings.model_path.resolve())
        if not active:
            if not promoted:
                promote(model_id, operator_id)
            with SessionLocal() as db:
                row = db.get(UploadedModel, model_id)
                db.add(AuditLog(admin_user_id=operator_id, action="model.activation.delegated_authorization", resource_type="uploaded_model",
                                resource_id=str(model_id), detail={"authorization": "explicit user request", "execution_channel": "operator_cli",
                                    "review_type": "user_delegated_automated_technical_review"}))
                activate(db, row, operator_id)
        with SessionLocal() as db:
            row = db.get(UploadedModel, model_id)
            if not row.is_active or not has_current_approval(db, row, latest_evaluation(db, row)):
                raise ValueError("Activated version failed current approval checks")
            result = {"id": row.id, "name": row.name, "state": row.lifecycle_state, "active": row.is_active,
                      "reviewer_id": row.approved_by, "operator_id": operator_id, "analysis_years": row.metadata_json["inference_contract"]["analysis_years"],
                      "review_type": "user_delegated_automated_technical_review", "independent_human_review": False}
        results.append(result)
        dump(root / "activation_results.json", results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
