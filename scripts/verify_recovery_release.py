"""Verify signed recovery packets with the application's configured trust store.

Collects hash-checked evidence for independent review. Never imports, approves,
promotes or activates a model, and never reads private keys.
"""
from __future__ import annotations

import json
from pathlib import Path

from app.services.model_release_manifest import parse_manifest_bytes, verify_release_manifest
from scripts.audit_model_recovery import digest, dump


def main():
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.db.models.uploaded_model import UploadedModel, UploadedModelReview
    root = Path("var/model_recovery")
    settings = get_settings()
    results = []
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("This recovery verifier permits local DB only")
        for card in json.loads((root / "new_builds.json").read_text()):
            source = root / "new_builds" / card["name"]
            packet = root / "release_packets" / card["name"]
            meta = json.loads((packet / "metadata.scope-proposed.json").read_text())
            signed = parse_manifest_bytes((packet / "manifest.owner-signed.json").read_bytes())
            if digest(source / meta["frozen_ensemble_file"]) != card["artifact_sha256"]:
                raise ValueError("Artifact differs from the reviewed candidate")
            verified = verify_release_manifest(signed, artifact_sha256=card["artifact_sha256"],
                expected_model={**signed["model"], "name": card["name"], "feature_names": meta["feature_names"],
                                "inference_contract": meta["inference_contract"]}, settings=settings)
            if signed.get("release_evidence") != meta.get("release_evidence"):
                raise ValueError("Signed evidence does not match proposed metadata")
            if signed["inference_contract"]["analysis_years"] != [meta["reference_year"]]:
                raise ValueError("Recovery release must remain source-year only")
            mapping = {p.name: p for p in source.iterdir() if p.is_file()}
            mapping["provider_probe.json"] = root / "provider_probe.json"
            for path in ("app/services/carbon_saved_models.py", "app/services/carbon_pool_service.py",
                         "app/services/model_release_manifest.py", "scripts/verify_recovery_features.py",
                         "scripts/prepare_recovery_review.py"):
                mapping[Path(path).name] = Path(path)
            evidence_dir = packet / "evidence"
            evidence_dir.mkdir(exist_ok=True)
            for name, sha in signed["release_evidence"].items():
                origin = mapping[name]
                if digest(origin) != sha:
                    raise ValueError(f"Signed evidence changed: {name}")
                destination = evidence_dir / name
                if destination.exists() and digest(destination) != sha:
                    raise ValueError(f"Refusing to overwrite changed evidence: {name}")
                if not destination.exists():
                    destination.write_bytes(origin.read_bytes())
            artifact = packet / meta["frozen_ensemble_file"]
            if artifact.exists() and digest(artifact) != card["artifact_sha256"]:
                raise ValueError("Packet artifact conflicts")
            if not artifact.exists():
                artifact.write_bytes((source / meta["frozen_ensemble_file"]).read_bytes())
            proof = json.loads((evidence_dir / "feature_extraction_verification.json").read_text())
            if (not proof.get("pass") or proof["preprocessing_version"] != signed["inference_contract"]["preprocessing_version"]
                    or proof["artifact_sha256"] != card["artifact_sha256"]):
                raise ValueError("Feature extraction proof does not bind this release")
            row = db.query(UploadedModel).filter_by(name=card["name"]).one_or_none()
            status = json.loads((packet / "readiness.json").read_text())
            evaluation = None
            approval_current = False
            live_serving_verified = False
            review_governance = (row.metadata_json or {}).get("review_governance", {}) if row else {}
            if row is not None and row.lifecycle_state in {"evaluated", "review_pending", "approved", "active"}:
                from app.services.model_lifecycle import latest_evaluation
                evaluation = latest_evaluation(db, row)
            if row is not None and row.lifecycle_state == "active":
                from app.services.model_lifecycle import has_current_approval
                approval_current = has_current_approval(db, row, evaluation)
                decision = db.query(UploadedModelReview).filter_by(model_id=row.id, reviewer_id=row.approved_by,
                    artifact_sha256=row.artifact_sha256, evaluation_id=evaluation.id, decision="approved").order_by(UploadedModelReview.id.desc()).first()
                if decision and decision.reason.startswith("USER-DELEGATED AUTOMATED TECHNICAL REVIEW"):
                    review_governance = {"type": "user_delegated_automated_technical_review", "independent_human_review": False}
                probe_path = root / "active_serving_probe.json"
                if probe_path.exists():
                    live_serving_verified = any(p.get("id") == row.id and p.get("artifact_sha256") == row.artifact_sha256
                        and p.get("approval_digest") == row.approval_digest and p.get("active_saved_model_inference_pass")
                        and p.get("map_descriptor_created") and all(p.get("scope_rejection_checks", {}).values())
                        for p in json.loads(probe_path.read_text()))
            if row is None:
                blockers = ["actor_assignment_and_staging", "independent_server_evaluation", "independent_human_review", "operator_promotion_and_activation"]
            elif row.lifecycle_state == "review_pending":
                blockers = ["independent_human_review", "operator_promotion_and_activation", "application_end_to_end_validation"]
            elif row.lifecycle_state == "active" and approval_current:
                blockers = [] if live_serving_verified else ["live_active_serving_validation"]
            else:
                blockers = ["complete_authenticated_lifecycle_and_confirm_running_application"]
            status.update(signature_verified_with_configured_trust=True, signing_key_id=verified.key_id,
                          signed_manifest_sha256=verified.manifest_sha256, source_year_scope_signed=True,
                          evidence_hashes_verified=True, registered_model_id=row.id if row else None,
                          lifecycle_state=row.lifecycle_state if row else "not_registered",
                          server_evaluation_id=evaluation.id if evaluation else None,
                          evaluated_by=evaluation.evaluated_by if evaluation else None,
                          imported_by=row.imported_by if row else None,
                          is_active=row.is_active if row else False,
                          current_approval_valid=approval_current,
                          local_serving_ready=bool(row and row.is_active and approval_current and live_serving_verified),
                          review_type=review_governance.get("type"),
                          independent_human_review=review_governance.get("independent_human_review", False),
                          running_server_configuration_reload_required=True,
                          blockers=blockers,
                          production_ready=False)
            dump(packet / "readiness.json", status)
            results.append(status)
            print(json.dumps({k: status[k] for k in ("name", "source_year_scope_signed", "signature_verified_with_configured_trust",
                                                      "feature_extraction_verified", "registered_model_id", "blockers")}), flush=True)
    dump(root / "release_readiness.json", results)


if __name__ == "__main__":
    main()
