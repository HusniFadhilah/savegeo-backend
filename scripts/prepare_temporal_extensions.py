"""Prepare explicitly exploratory 2026 extensions of the signed Java ensembles.

This creates new immutable release identities and packets. It does not mutate
the registry, sign manifests, review, promote, or activate anything.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from scripts.audit_model_recovery import digest, dump


ROOT = Path("var/model_recovery")
TARGET_YEAR = 2026
DISPLAY_NAMES = {
    "CTREES_AGB_100M": "CTrees 2025 · Estimasi eksploratif 2026",
    "ESA_CCI_BIOMASS_V7_COG": "ESA CCI 2024 · Estimasi eksploratif 2026",
    "GEDI_L4D": "GEDI L4D 2023 · Estimasi eksploratif 2026",
}


def main():
    cards = json.loads((ROOT / "new_builds.json").read_text(encoding="utf-8"))
    review = json.loads((ROOT / "delegated_technical_review.json").read_text(encoding="utf-8"))
    review_by_name = {item["name"]: item for item in review}
    output = ROOT / "temporal_extensions"
    output.mkdir(parents=True, exist_ok=True)
    prepared = []

    for card in cards:
        source = ROOT / "new_builds" / card["name"]
        source_packet = ROOT / "release_packets" / card["name"]
        source_meta = json.loads((source_packet / "metadata.scope-proposed.json").read_text(encoding="utf-8"))
        meta = json.loads(json.dumps(source_meta))
        reference_year = int(meta["reference_year"])
        if reference_year >= TARGET_YEAR:
            raise ValueError("Temporal extension year must be later than the reference year")
        source_hash = digest(source / meta["frozen_ensemble_file"])
        if source_hash != card["artifact_sha256"]:
            raise ValueError(f"Artifact digest changed for {card['name']}")
        assessment = review_by_name[card["name"]]
        if assessment.get("decision") != "approve_for_scoped_reference_raster_estimation":
            raise ValueError(f"Source-year technical review is incomplete for {card['name']}")

        new_name = f"{card['name']}_exploratory_2026"
        packet = output / new_name
        if packet.exists():
            raise FileExistsError(f"Refusing to overwrite temporal extension packet: {packet}")
        evidence_dir = packet / "evidence"
        evidence_dir.mkdir(parents=True)
        artifact_name = meta["frozen_ensemble_file"]
        shutil.copyfile(source / artifact_name, packet / artifact_name)
        shutil.copyfile(source / "training.csv", evidence_dir / "training.csv")
        shutil.copyfile(source / "holdout.csv", evidence_dir / "holdout.csv")
        shutil.copyfile(source / "training_groups.json", evidence_dir / "training_groups.json")
        shutil.copyfile(source / "training_data.json", packet / "training_data.json")
        shutil.copyfile(source_packet / "evidence" / "feature_extraction_verification.json",
                        evidence_dir / "feature_extraction_verification.json")
        shutil.copyfile(source_packet / "evidence" / "feature_extraction_comparison.csv",
                        evidence_dir / "feature_extraction_comparison.csv")
        shutil.copyfile(ROOT / "provider_probe.json", evidence_dir / "source_year_provider_probe.json")
        shutil.copyfile(ROOT / "delegated_technical_review.json", evidence_dir / "source_year_technical_review.json")

        temporal_assessment = {
            "schema": "savegeo-temporal-extrapolation-assessment/v1",
            "release_name": new_name,
            "artifact_sha256": source_hash,
            "training_reference_year": reference_year,
            "permitted_analysis_year": TARGET_YEAR,
            "decision_scope": "exploratory_temporal_extrapolation_only",
            "user_authorization": "User requested that the existing model be allowed to estimate 2026.",
            "source_year_spatial_holdout_metrics": assessment["holdout_metrics"],
            "source_year_training_count": card["training_count"],
            "source_year_holdout_count": card["holdout_count"],
            "temporal_validation": "not_performed",
            "field_validation": "not_performed",
            "2026_reference_labels": "not_available_in_this_release_packet",
            "predictor_window": "2026 calendar-year observations currently available from GEE; year is incomplete at release review date.",
            "accuracy_interpretation": "Source-year spatial holdout metrics do not estimate 2026 temporal-transfer accuracy.",
            "required_user_facing_disclosures": [
                "This is an exploratory model estimate for 2026, not a 2026 biomass measurement.",
                "Displayed R2/RMSE/MAE/bias describe source-year spatial holdout agreement only.",
                "Temporal transfer and field accuracy for 2026 have not been validated.",
                "The 2026 satellite composite is partial until the calendar year and provider ingestion are complete.",
                "The existing Java bbox, target, units, and 300 m feature support remain enforced.",
            ],
        }
        dump(evidence_dir / "temporal_scope_assessment.json", temporal_assessment)

        contract = meta["inference_contract"]
        contract["analysis_years"] = [TARGET_YEAR]
        contract["temporal_extrapolation"] = {
            "mode": "exploratory_extrapolation",
            "reference_year": reference_year,
            "extrapolation_years": [TARGET_YEAR],
            "validation_status": "not_temporally_validated",
            "year_composite_status": "partial_until_calendar_year_complete",
            "as_of_date": "2026-12-04",
            "rationale": "User requested a 2026 estimate; source-year spatial holdout evidence is retained, but no temporal or 2026 field validation is claimed.",
        }
        meta["display_name"] = DISPLAY_NAMES.get(meta["target_dataset_key"], f"{card['name']} · 2026 exploratory")
        meta["model_name"] = new_name
        meta["release_scope_status"] = "signed_exploratory_temporal_extrapolation_pending_review"
        limitations = meta.get("limitations") or []
        limitations = list(limitations) if isinstance(limitations, list) else [str(limitations)]
        limitations.append("2026 is an exploratory temporal extrapolation; temporal and field accuracy are not validated, and the current-year composite is partial.")
        meta["limitations"] = limitations

        evidence_files = {
            "training.csv": digest(evidence_dir / "training.csv"),
            "holdout.csv": digest(evidence_dir / "holdout.csv"),
            "training_groups.json": digest(evidence_dir / "training_groups.json"),
            "feature_extraction_verification.json": digest(evidence_dir / "feature_extraction_verification.json"),
            "feature_extraction_comparison.csv": digest(evidence_dir / "feature_extraction_comparison.csv"),
            "source_year_provider_probe.json": digest(evidence_dir / "source_year_provider_probe.json"),
            "source_year_technical_review.json": digest(evidence_dir / "source_year_technical_review.json"),
            "temporal_scope_assessment.json": digest(evidence_dir / "temporal_scope_assessment.json"),
        }
        for relative in (
            "app/services/carbon_saved_models.py",
            "app/services/carbon_pool_service.py",
            "app/services/carbon_snapshot_service.py",
            "app/services/model_release_manifest.py",
            "app/inference/safe_ensemble.py",
            "scripts/model_release.py",
            "scripts/prepare_temporal_extensions.py",
        ):
            evidence_files[Path(relative).name] = digest(Path(relative))
        meta["release_evidence"] = evidence_files
        dump(packet / "metadata.scope-proposed.json", meta)

        code_hashes = [digest(Path(relative)) for relative in (
            "app/services/carbon_saved_models.py", "app/services/carbon_pool_service.py",
            "app/services/carbon_snapshot_service.py", "app/services/model_release_manifest.py",
            "app/inference/safe_ensemble.py", "scripts/model_release.py",
            "scripts/prepare_temporal_extensions.py")]
        code_revision = hashlib.sha256("".join(code_hashes).encode("ascii")).hexdigest()
        prepared.append({
            "source_name": card["name"], "name": new_name, "version": "2.1-exploratory-2026",
            "reference_year": reference_year, "analysis_years": [TARGET_YEAR],
            "artifact_sha256": source_hash, "artifact": str((packet / artifact_name).resolve()),
            "metadata": str((packet / "metadata.scope-proposed.json").resolve()),
            "training_data": str((packet / "training_data.json").resolve()),
            "holdout": str((evidence_dir / "holdout.csv").resolve()),
            "training_groups": str((evidence_dir / "training_groups.json").resolve()),
            "dataset_name": f"{card['name']} source-year spatial holdout",
            "dataset_source": f"retained:{meta['target_dataset_key']}_{reference_year}.csv",
            "key_id": "owner-device-b45ad22ed619",
            "build_id": "savegeo-exploratory-2026-v1",
            "code_revision": code_revision,
            "assessment_sha256": digest(evidence_dir / "temporal_scope_assessment.json"),
            "temporal_validation": "not_performed",
        })
        print(json.dumps(prepared[-1]))

    dump(output / "prepared.json", prepared)


if __name__ == "__main__":
    main()
