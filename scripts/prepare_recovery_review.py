"""Prepare source-year-only review packets without assuming human approval.

Recomputes held-out metrics, verifies artifact/data/evidence bindings, and writes
an explicit technical scope proposal. No DB, network, private keys or activation.
Run again after feature verification; incomplete packets remain visibly blocked.
"""
from __future__ import annotations

import hashlib
import json
import argparse
from pathlib import Path
from types import SimpleNamespace

from app.services.model_release_manifest import canonical_json_bytes, evaluation_report
from scripts.audit_model_recovery import digest, dump


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-id", help="Actual release owner's public key ID; does not establish deployment trust")
    args = parser.parse_args()
    from app.api.routes.admin import _compute_uploaded_model_evaluation
    from app.services.carbon_saved_models import validate_serving_contract
    root = Path("var/model_recovery")
    provider = json.loads((root / "provider_probe.json").read_text())
    probes = {p["name"]: p for p in provider.get("research_model_probes", [])}
    results = []
    for card in json.loads((root / "new_builds.json").read_text()):
        source = root / "new_builds" / card["name"]
        target = root / "release_packets" / card["name"]
        target.mkdir(parents=True, exist_ok=True)
        meta = json.loads((source / "metadata.json").read_text())
        artifact = source / meta["frozen_ensemble_file"]
        if digest(artifact) != card["artifact_sha256"] or meta["artifact_sha256"] != card["artifact_sha256"]:
            raise ValueError("Artifact hash mismatch")
        training = json.loads((source / "training_data.json").read_text())
        if digest(source / "training.csv") != training[0]["sha256"]:
            raise ValueError("Training data hash mismatch")
        raw = (source / "holdout.csv").read_bytes()
        groups = set(json.loads((source / "training_groups.json").read_text()))
        sha, metrics, evidence = _compute_uploaded_model_evaluation(raw, artifact, meta["feature_names"], "observed", "group_id", groups, "carbon", "gee_saved_ensemble")
        if sha != card["artifact_sha256"]:
            raise ValueError("Evaluation artifact mismatch")
        evidence.update(split_method="spatial_holdout", target_unit=meta["target_unit"],
                        target_unit_status="declared_by_evaluator_not_independently_verified",
                        dataset_source=f"retained:{meta['target_dataset_key']}_{meta['reference_year']}.csv")
        report = evaluation_report(SimpleNamespace(artifact_sha256=sha), SimpleNamespace(
            dataset_sha256=hashlib.sha256(raw).hexdigest(), manifest=evidence, metrics=metrics))
        if canonical_json_bytes(report) != (source / "evaluation_report.json").read_bytes():
            raise ValueError("Retained report does not reproduce")
        proposal = {"schema": "savegeo-release-scope-proposal/v1", "artifact_sha256": sha,
                    "analysis_years": [meta["reference_year"]], "training_bbox": meta["training_bbox"],
                    "target_pool": meta["target_pool"], "target_unit": meta["target_unit"],
                    "decision_status": "technical_recommendation_pending_release_owner_signature",
                    "rationale": "Only the reference year has source-year spatial holdout evidence. No temporal transfer evidence exists.",
                    "interpretation": "Agreement with a reference carbon raster, not independent field-measured biomass accuracy",
                    "excluded_years": "All years other than the explicit analysis_years; includes 2026",
                    "out_of_domain": "Reject AOIs extending beyond training_bbox"}
        meta["inference_contract"]["analysis_years"] = proposal["analysis_years"]
        meta["release_scope_status"] = proposal["decision_status"]
        blockers = ["release_owner_identity_and_signature", "trusted_public_key", "independent_server_evaluation", "independent_human_review", "operator_promotion_and_activation"]
        proof_path = source / "feature_extraction_verification.json"
        proof = json.loads(proof_path.read_text()) if proof_path.exists() else None
        if proof and proof.get("pass"):
            meta["inference_contract"]["preprocessing_version"] = proof["preprocessing_version"]
            meta["inference_contract"]["predictors"] = proof["predictors"]
        validate_serving_contract(meta)
        if (not proof or not proof.get("pass") or proof.get("artifact_sha256") != sha
                or proof.get("year") != meta["reference_year"] or proof.get("source_sha256") != card["source_sha256"]
                or proof.get("requested_samples", 0) < 24 or proof.get("requested_samples") != proof.get("returned_samples")
                or set(proof.get("features", {})) != set(meta["feature_names"])
                or any(not item.get("pass") for item in proof.get("features", {}).values())
                or digest(source / "feature_extraction_comparison.csv") != proof.get("comparison_sha256")):
            blockers.append("live_feature_extraction_verification")
        probe = probes.get(card["name"], {})
        if (probe.get("artifact_sha256") != sha or not probe.get("parity_pass_at_1e_4")
                or probe.get("preprocessing_version") != meta["inference_contract"]["preprocessing_version"]):
            blockers.append("live_numeric_prediction_parity")
        evidence_files = {"evaluation_report.json": digest(source / "evaluation_report.json"),
                          "holdout.csv": digest(source / "holdout.csv"), "training.csv": digest(source / "training.csv"),
                          "training_groups.json": digest(source / "training_groups.json"),
                          "provider_probe.json": digest(root / "provider_probe.json")}
        if proof:
            evidence_files["feature_extraction_verification.json"] = digest(proof_path)
            evidence_files["feature_extraction_comparison.csv"] = digest(source / "feature_extraction_comparison.csv")
        for code in ("app/services/carbon_saved_models.py", "app/services/carbon_pool_service.py",
                     "app/services/model_release_manifest.py", "scripts/verify_recovery_features.py",
                     "scripts/prepare_recovery_review.py"):
            evidence_files[Path(code).name] = digest(Path(code))
        meta["release_evidence"] = evidence_files
        manifest = json.loads((source / "manifest.incomplete-draft.json").read_text())
        manifest["inference_contract"] = meta["inference_contract"]
        manifest["scope"] = {"geographic": json.dumps(proposal["training_bbox"]), "temporal": json.dumps(proposal["analysis_years"])}
        manifest["release_evidence"] = evidence_files
        if args.key_id:
            manifest["key_id"] = args.key_id
        # key_id remains null until the real owner supplies a trusted key.
        dump(target / "metadata.scope-proposed.json", meta)
        dump(target / "manifest.owner-draft.json", manifest)
        dump(target / "scope_proposal.json", proposal)
        status = {"name": card["name"], "artifact_sha256": sha, "proposed_years": proposal["analysis_years"],
                  "evaluation_recomputed": True, "metrics": metrics, "feature_extraction_verified": "live_feature_extraction_verification" not in blockers,
                  "numeric_gee_parity_verified": "live_numeric_prediction_parity" not in blockers,
                  "release_evidence": evidence_files, "blockers": blockers, "production_ready": False}
        dump(target / "readiness.json", status)
        checklist = f"""# Independent review: {card['name']}

Artifact SHA-256: `{sha}`

Proposed year: {meta['reference_year']}; Java bbox: {meta['training_bbox']}.
Target: {meta['target_pool']} ({meta['target_unit']}); feature grid: {meta['sample_scale_m']} m.

## Required review decisions

- Verify artifact, retained data and evidence SHA-256 against readiness.json.
- Recompute evaluation independently using the retained holdout and training groups.
- Inspect spatial group separation and 600 m buffering, train-only algorithm selection, and source data provenance.
- Inspect live extraction comparison for every feature, masks, projection, scene selection, units and source year.
- Inspect live GEE numeric parity and Semarang reference-year statistics.
- Judge whether R2/RMSE/MAE/bias are acceptable for the intended reference-raster use; record rationale, no universal threshold is assumed.
- Acknowledge no field or temporal accuracy validation, historic source-data exploration, 300 m support, and rejection of 2026/out-of-domain use.
- Verify owner's signed manifest against a public key provisioned independently in the trust store.
- Record approve/reject, reason and reviewer identity using the authenticated review endpoint after server evaluation and signature attachment.

## Unfilled human decision

Reviewer identity: PENDING
Decision and rationale: PENDING
Review date: PENDING

This document is a review request. It is not an approval or signature.
Owner draft must be regenerated by model_release prepare after the real server evaluation.
"""
        (target / "INDEPENDENT_REVIEW.md").write_text(checklist, encoding="utf-8")
        results.append(status)
        print(json.dumps({"name": card["name"], "proposed_years": proposal["analysis_years"], "blockers": blockers}), flush=True)
    dump(root / "release_readiness.json", results)


if __name__ == "__main__":
    main()
